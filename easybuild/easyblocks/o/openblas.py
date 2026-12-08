"""
EasyBuild support for building and installing OpenBLAS, implemented as an easyblock

@author: Andrew Edmondson (University of Birmingham)
@author: Alex Domingo (Vrije Universiteit Brussel)
@author: Jasper Grimm (University of York)
@author: Kenneth Hoste (Ghent University)
@author: Åke Sandgren (Umeå University)
"""
import os
import re
from easybuild.tools import LooseVersion
from easybuild.easyblocks.generic.cmakemake import CMakeMake
from easybuild.framework.easyconfig import CUSTOM
from easybuild.tools.build_log import EasyBuildError, print_warning
from easybuild.tools.config import build_option
from easybuild.tools.filetools import apply_regex_substitutions, symlink
from easybuild.tools.run import run_shell_cmd
from easybuild.tools.systemtools import AARCH64, POWER, get_cpu_architecture, get_shared_lib_ext
from easybuild.tools.toolchain.compiler import OPTARCH_GENERIC
import easybuild.tools.environment as env

TARGET = 'TARGET'


class EB_OpenBLAS(CMakeMake):
    """Support for building/installing OpenBLAS."""

    @staticmethod
    def extra_options():
        """Custom easyconfig parameters for OpenBLAS easyblock."""
        extra_vars = {
            'enable_ilp64': [True, "Also build OpenBLAS with 64-bit integer support", CUSTOM],
            'ilp64_lib_suffix': ['64', "Library name suffix to use when building with 64-bit integers", CUSTOM],
            'ilp64_symbol_suffix': ['64_', "Symbol suffix to use when building with 64-bit integers", CUSTOM],
            'max_failing_lapack_tests_num_errors': [0, "Maximum number of LAPACK tests failing "
                                                    "due to numerical errors", CUSTOM],
            'max_failing_lapack_tests_other_errors': [0, "Maximum number of LAPACK tests failing "
                                                      "due to non-numerical errors", CUSTOM],
        }

        return CMakeMake.extra_options(extra_vars)

    def __init__(self, *args, **kwargs):
        """ Ensure iterative build if also building with 64-bit integer support """
        super().__init__(*args, **kwargs)

        self.niter = 1
        if self.cfg['enable_ilp64']:
            if not isinstance(self.cfg['configopts'], list):
                self.niter = 1 + sum([bool(self.cfg[x]) for x in ['ilp64_lib_suffix', 'ilp64_symbol_suffix']])
            else:
                print_warning("configopts cannot be a list when 'enable_ilp64' is enabled; ignoring 'enable_ilp64'")
                self.cfg['enable_ilp64'] = False

        self.default_opts = {
            'BUILD_SHARED_LIBS': 'ON',
            'BUILD_STATIC_LIBS': 'ON',
            'USE_OPENMP': '1',
            'USE_THREAD': '1',
        }

    def run_all_steps(self, *args, **kwargs):
        """ run builds for lp64, ilp64, and symbol-rewrite if requested """

        # keep track of config/build/installopts specified in easyconfig
        # file, so we can include them in each iteration later
        common_config_opts = self.cfg['configopts']
        common_build_opts = self.cfg['buildopts']
        common_install_opts = self.cfg['installopts']

        self.cfg['configopts'] = []
        self.cfg['buildopts'] = []
        self.cfg['installopts'] = []

        ilp64_lib_opts = {
            'INTERFACE64': '1',
        }
        ilp64_symbol_opts = {
            'INTERFACE64': '1',
            'SYMBOLSUFFIX': self.cfg['ilp64_symbol_suffix'],
            'SUFFIX64': self.cfg['ilp64_symbol_suffix'],
        }

        if LooseVersion(self.version) < LooseVersion('0.3.6') and get_cpu_architecture() == POWER:
            # There doesn't seem to be a POWER9 option yet, but POWER8 should work.
            print_warning("OpenBLAS 0.3.5 and lower have known issues on POWER systems")
            self.default_opts[TARGET] = 'POWER8'

        # special care must be taken when performing a generic build of OpenBLAS
        if build_option('optarch') == OPTARCH_GENERIC:
            self.default_opts['DYNAMIC_ARCH'] = '1'

            if get_cpu_architecture() == AARCH64:
                # when building for aarch64/generic, we also need to set TARGET=ARMV8 to make sure
                # that the driver parts of OpenBLAS are compiled generically;
                # see also https://github.com/OpenMathLib/OpenBLAS/issues/4945
                self.default_opts[TARGET] = 'ARMV8'

                # use -mtune=generic rather than -mcpu=generic in $CFLAGS for aarch64/generic,
                # because -mcpu=generic implies a particular -march=armv* which clashes with those used by OpenBLAS
                # when building with DYNAMIC_ARCH=1
                cflags = os.getenv('CFLAGS').replace('-mcpu=generic', '-mtune=generic')
                self.log.info("Replaced -mcpu=generic with -mtune=generic in $CFLAGS")
                env.setvar('CFLAGS', cflags)

        # Setup all builds
        for idx in range(self.niter):
            copts = []
            all_opts = self.default_opts.copy()
            if idx > 0 and self.cfg['enable_ilp64']:
                # update config options for ILP64
                if self.cfg['ilp64_lib_suffix'] and self.cfg['ilp64_symbol_suffix']:
                    if idx == 1:
                        all_opts.update(ilp64_lib_opts)
                    else:
                        all_opts.update(ilp64_symbol_opts)
                elif self.cfg['ilp64_lib_suffix']:
                    all_opts.update(ilp64_lib_opts)
                elif self.cfg['ilp64_symbol_suffix']:
                    all_opts.update(ilp64_symbol_opts)

            for key in sorted(all_opts.keys()):
                if f'{key}=' not in self.cfg['configopts']:
                    copts.append(f"-D{key}='{all_opts[key]}'")

            self.cfg.update('configopts', ' '.join(copts + [common_config_opts]))
            self.cfg.update('buildopts', ' '.join([common_build_opts]))
            self.cfg.update('installopts', ' '.join([common_install_opts]))

        test_opts, pre_test_opts = self.cfg['testopts'], self.cfg['pretestopts']
        # Try to limit parallelism for the tests. If OMP_NUM_THREADS or OPENBLAS_NUM_THREADS is already set,
        # use the existing value. If not, we'll set OMP_NUM_THREADS for OpenBLAS built with OpenMP, and
        # OPENBLAS_NUM_THREADS if built with threads.
        parallelism_env = ''
        if re.search(r'USE_OPENMP=["\']?1', test_opts) and 'OMP_NUM_THREADS' not in pre_test_opts:
            parallelism_env += f'export OMP_NUM_THREADS={self.cfg.parallel} && '
        if re.search(r'USE_THREAD=["\']?1', test_opts) and 'OPENBLAS_NUM_THREADS' not in pre_test_opts:
            parallelism_env += f'export OPENBLAS_NUM_THREADS={self.cfg.parallel} && '

        self.cfg['pretestopts'] = f"{parallelism_env} {pre_test_opts}"

        return super().run_all_steps(*args, **kwargs)

    def install_step(self):
        """ Custom install step for OpenBLAS """

        super().install_step()

        shlib_ext = get_shared_lib_ext()
        if self.cfg['enable_ilp64']:
            if self.iter_idx == self.niter - 1:
                # fix library name from INTERFACE=1 build
                filepath = os.path.join(self.installdir, 'lib', 'libopenblas')
                filepath_64 = filepath + '_64'
                filepath64 = filepath + '64'
                for sfx in ['a', shlib_ext]:
                    if os.path.exists(filepath_64 + f'.{sfx}'):
                        symlink(filepath_64 + f'.{sfx}', filepath64 + f'.{sfx}', use_abspath_source=False)

    def check_lapack_test_results(self, test_output):
        """Check output of OpenBLAS' LAPACK test suite ('make lapack-test')."""

        # example:
        #                         -->   LAPACK TESTING SUMMARY  <--
        # SUMMARY                 nb test run     numerical error         other error
        # ================        ===========     =================       ================
        # ...
        # --> ALL PRECISIONS      4116982         4172    (0.101%)        0       (0.000%)
        test_summary_pattern = r'\s+'.join([
            r"^--> ALL PRECISIONS",
            r"(?P<test_cnt>[0-9]+)",
            r"(?P<test_fail_num_error>[0-9]+)\s+\([0-9.]+\%\)",
            r"(?P<test_fail_other_error>[0-9]+)\s+\([0-9.]+\%\)",
        ])
        regex = re.compile(test_summary_pattern, re.M)
        res = regex.search(test_output)
        if res:
            (tot_cnt, fail_cnt_num_errors, fail_cnt_other_errors) = [int(x) for x in res.groups()]
            msg = "%d LAPACK tests run - %d failed due to numerical errors - %d failed due to other errors"
            self.log.info(msg, tot_cnt, fail_cnt_num_errors, fail_cnt_other_errors)

            if fail_cnt_other_errors > self.cfg['max_failing_lapack_tests_other_errors']:
                raise EasyBuildError("Too many LAPACK tests failed due to non-numerical errors: %d (> %d)",
                                     fail_cnt_other_errors, self.cfg['max_failing_lapack_tests_other_errors'])

            if fail_cnt_num_errors > self.cfg['max_failing_lapack_tests_num_errors']:
                raise EasyBuildError("Too many LAPACK tests failed due to numerical errors: %d (> %d)",
                                     fail_cnt_num_errors, self.cfg['max_failing_lapack_tests_num_errors'])
        else:
            raise EasyBuildError("Failed to find test summary using pattern '%s' in test output: %s",
                                 test_summary_pattern, test_output)

    def test_step(self):
        """ Mandatory test step plus extra test of lapack results"""

        super().test_step()

        cmd = os.path.join('..', f'{self.name}-{self.version}', 'lapack-netlib', 'lapack_testing.py')
        cmd = f"{cmd} --dir " + os.path.join('lapack-netlib', 'TESTING')
        res = run_shell_cmd(cmd)

        # Raise an error if any test failed
        regex = re.compile("^((?!printf).)*FATAL ERROR", re.M)
        errors = regex.findall(res.output)
        if errors:
            raise EasyBuildError("Found %d fatal errors in test output!", len(errors))

        # check number of failing LAPACK tests more closely
        self.check_lapack_test_results(res.output)

    def sanity_check_step(self):
        """ Custom sanity check for OpenBLAS """
        shlib_ext = get_shared_lib_ext()
        inc_files = ['cblas.h', 'f77blas.h', 'lapacke_config.h', 'lapacke.h',
                      'lapacke_mangling.h', 'lapacke_utils.h', 'openblas_config.h']
        custom_paths = {
            'files': [f'include/openblas/{x}' for x in inc_files] + 
                     ['lib/libopenblas.a', f'lib/libopenblas.{shlib_ext}'],
            'dirs': [],
        }

        if self.cfg['enable_ilp64']:
            for suffixtype in 'lib', 'symbol':
                filename_suffix = self.cfg[f'ilp64_{suffixtype}_suffix']
                if filename_suffix:
                    custom_paths['files'].extend(f"lib/libopenblas{filename_suffix}.{ext}"
                                                 for ext in ['a', shlib_ext])

        super().sanity_check_step(custom_paths=custom_paths)
