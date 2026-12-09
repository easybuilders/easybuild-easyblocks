# -*- coding: utf-8 -*-
##
# Copyright 2009-2026 Ghent University
#
# This file is part of EasyBuild,
# originally created by the HPC team of Ghent University (http://ugent.be/hpc/en),
# with support of Ghent University (http://ugent.be/hpc),
# the Flemish Supercomputer Centre (VSC) (https://vscentrum.be/nl/en),
# the Hercules foundation (http://www.herculesstichting.be/in_English)
# and the Department of Economy, Science and Innovation (EWI) (http://www.ewi-vlaanderen.be/en).
#
# https://github.com/easybuilders/easybuild
#
# EasyBuild is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation v2.
#
# EasyBuild is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with EasyBuild.  If not, see <http://www.gnu.org/licenses/>.
##
"""
@author: Pavel Grochal (INUITS)
@author: Kenneth Hoste (Ghent University)
@author: Alan O'Cais (Juelich Supercomputing Centre)
@author: Arkadiy Davydov (University of Warwick)
"""

import glob
import os
import re
import tempfile
import copy
from easybuild.tools import LooseVersion

import easybuild.tools.environment as env
import easybuild.tools.toolchain as toolchain
from easybuild.base import fancylogger
from easybuild.easyblocks.python import set_py_env_vars
from easybuild.easyblocks.kokkos import KOKKOS_INTEL_PACKAGE_ARCH_LIST, KOKKOS_CPU_ARCH_LIST, KOKKOS_GPU_ARCH_TABLE
from easybuild.easyblocks.kokkos import KOKKOS_LEGACY_ARCH_MAPPING, KOKKOS_CPU_MAPPING
from easybuild.framework.easyconfig import CUSTOM, MANDATORY
from easybuild.tools.build_log import EasyBuildError, print_warning, print_msg
from easybuild.tools.config import build_option, IGNORE
from easybuild.tools.filetools import apply_regex_substitutions, copy_dir, copy_file, mkdir, read_file, which
from easybuild.tools.modules import get_software_root, get_software_version
from easybuild.tools.run import run_shell_cmd
from easybuild.tools.systemtools import AARCH64
from easybuild.tools.systemtools import get_avail_core_count, get_cpu_architecture, get_gpu_info, get_shared_lib_ext
from easybuild.tools.toolchain.compiler import OPTARCH_GENERIC

from easybuild.easyblocks.generic.cmakemake import CMakeMake

# lammps version, which caused the most changes. This may not be precise, but it does work with existing easyconfigs
ref_version = '29Sep2021'

_log = fancylogger.getLogger('easyblocks.lammps')


def translate_lammps_version(version, path=None):
    """
    Translate the LAMMPS version into something that can be used in a comparison.

    LAMMPS versions are of the form DDMMMYYYY[_updateN], e.g., 29Aug2024 or 29Aug2024_update2.
    """
    month_map = {
       "JAN": '01',
       "FEB": '02',
       "MAR": '03',
       "APR": '04',
       "MAY": '05',
       "JUN": '06',
       "JUL": '07',
       "AUG": '08',
       "SEP": '09',
       "OCT": '10',
       "NOV": '11',
       "DEC": '12'
    }
    items = [x for x in re.split(r'(\d+)', version) if x]

    if len(items) == 3:
        return f"{items[2]}.{month_map[items[1].upper()]}.{int(items[0]):02d}"
    elif len(items) == 5 and items[3] == '_update':
        return f"{items[2]}.{month_map[items[1].upper()]}.{int(items[0]):02d}.{items[4]}"
    else:
        # avoid failing miserably under --module-only --force
        if path and os.path.exists(path) and os.listdir(path):
            version_file = os.path.join(path, 'src', 'version.h')
            if os.path.exists(version_file):
                txt = read_file(os.path.join(path, 'src', 'version.h'))
                result = re.search(r'(?<=LAMMPS_VERSION \")\d+ \S+ \d+', txt)
                update = re.search(r'(?<=LAMMPS_UPDATE \")Update \d+', txt)
                if result:
                    day, month, year = result.group().split(' ')
                else:
                    raise EasyBuildError(f"Failed to parse LAMMPS version: '{txt}'")
                if update:
                    update_num = update.group().split(' ')[1]
                    return f"{year}.{month_map[month.upper()]}.{int(day):02d}.{update_num}"
                else:
                    return f"{year}.{month_map[month.upper()]}.{int(day):02d}"
            else:
                raise EasyBuildError(f"Expected to find version file at {version_file}, but it doesn't exist")
        else:
            raise ValueError(f"LAMMPS version {version} cannot be translated")


def get_ld_preload_value_cuda_stubs():
    """
    Determine value for $LD_PRELOAD that includes CUDA stub libraries
    """
    ld_preload = os.getenv('LD_PRELOAD')
    ld_preload = ld_preload.split(os.pathsep) if ld_preload else []

    cuda_stub_libs = [
            os.path.join('lib', 'stubs', 'libcuda.so'),
            os.path.join('lib64', 'stubs', 'libcuda.so.1')
    ]

    cuda_stub_lib_paths = []

    # check if CUDA stubs library is already included, to avoid doing so twice
    if not any(x.endswith(cuda_stub_libs[0]) for x in ld_preload):

        cuda_root = get_software_root('CUDA')
        cuda_stub_lib_paths = [os.path.join(cuda_root, x) for x in cuda_stub_libs]

        # make sure these paths exist before we shove them into $LD_PRELOAD
        for path in cuda_stub_lib_paths:
            if not os.path.exists(path):
                raise EasyBuildError(f"CUDA stub library at {path} does not exist!")

    return os.pathsep.join(cuda_stub_lib_paths + ld_preload)


class EB_LAMMPS(CMakeMake):
    """
    Support for building and installing LAMMPS
    """

    def __init__(self, *args, **kwargs):
        """LAMMPS easyblock constructor: determine whether we should build with CUDA support enabled."""
        super().__init__(*args, **kwargs)

        cuda_dep = 'cuda' in [dep['name'].lower() for dep in self.cfg.dependencies()]
        cuda_toolchain = hasattr(self.toolchain, 'COMPILER_CUDA_FAMILY')
        self.cuda = cuda_dep or cuda_toolchain

        self.cur_version = None

        # check if an NVIDIA GPU is available;
        # we need to know this because extra steps are required
        # when we're crosscompiling an NVIDIA GPU build on a CPU-only system
        gpus = get_gpu_info()
        self.nvidia_gpu_found = 'NVIDIA' in gpus

        # see https://gcc.gnu.org/onlinedocs/gcc/AArch64-Options.html for values that can be passed to -march
        self.aarch64_march_mapping = {
            'neoverse_n1': 'armv8.2-a',
            'neoverse_v1': 'armv8.4-a',
            'neoverse_v2': 'armv9-a',
        }

    def update_kokkos_cpu_mapping(self):
        """
        Update mapping to Kokkos CPU targets based on LAMMPS version
        """
        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('31Mar2017')):
            self.kokkos_cpu_mapping['neoverse_n1'] = 'ARMV81'
            self.kokkos_cpu_mapping['neoverse_v1'] = 'ARMV81'
            self.kokkos_cpu_mapping['cortex_a72'] = 'ARMV81'
            # we also need to replace the values for -march to avoid conflicts with compiler options used by Kokkos;
            # see also https://gcc.gnu.org/onlinedocs/gcc/AArch64-Options.html
            self.aarch64_march_mapping['neoverse_n1'] = 'armv8.1-a'
            self.aarch64_march_mapping['neoverse_v1'] = 'armv8.1-a'

        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('21sep2021')):
            self.kokkos_cpu_mapping['a64fx'] = 'A64FX'
            self.kokkos_cpu_mapping['zen4'] = 'ZEN3'

        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('2Aug2023')):
            self.kokkos_cpu_mapping['icelake'] = 'ICX'
            self.kokkos_cpu_mapping['sapphirerapids'] = 'SPR'
            self.kokkos_cpu_mapping['skylake'] = 'SKL'
        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('4Feb2025')):
            self.kokkos_cpu_mapping['neoverse_v2'] = 'ARMV9_GRACE'
        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('2Apr2025')):
            self.kokkos_cpu_mapping['zen4'] = 'ZEN4'
        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('22Jul2025')):
            self.kokkos_cpu_mapping['zen5'] = 'ZEN5'

        if LooseVersion(self.cur_version) > LooseVersion(translate_lammps_version('22Jul2025')):
            # for newer versions of LAMMPS (which include Kokkos 4.7+)
            # we should use ARMV84_SVE in kokkos_cpu_mapping for neoverse_v1,
            # see https://github.com/kokkos/kokkos/commit/16726efdd5cbe272fe873e0e73feb7d1befb8122
            print_warning(f"update_kokkos_cpu_mapping function needs to be updated for LAMMPS {self.version}!")

    def get_kokkos_arch(self, cuda_cc, kokkos_arch, cuda_pre_13_2=False):
        """
        Return KOKKOS ARCH in LAMMPS required format, which is 'CPU_ARCH' and 'GPU_ARCH'.

        see: https://docs.lammps.org/Build_extras.html#kokkos
        """
        # CPU arch
        # NOTE: if the CPU KOKKOS_ARCH flag is specified, Kokkos will add the correspondent `-march` and `-mtune` flags
        # to the compiler flags, which may override the ones set by EasyBuild.
        # https://github.com/lammps/lammps/blob/stable_29Aug2024/lib/kokkos/cmake/kokkos_arch.cmake#L228-L531
        processor_arch = None
        if kokkos_arch:
            # If someone is trying a manual override for this case, let them
            if kokkos_arch not in KOKKOS_CPU_ARCH_LIST:
                warning_msg = "Specified CPU ARCH (%s) " % kokkos_arch
                warning_msg += "was not found in listed options [%s]." % KOKKOS_CPU_ARCH_LIST
                warning_msg += "Still might work though."
                print_warning(warning_msg)
            processor_arch = kokkos_arch
        elif build_option('optarch') == OPTARCH_GENERIC:
            # For generic Arm builds we use an existing target;
            # this ensures that KOKKOS_ARCH_ARM_NEON is enabled (Neon is required for armv8-a).
            # For other architectures we set a custom/non-existent type, which will disable all optimizations,
            # and it should use the compiler (optimization) flags set by EasyBuild for this architecture.
            if get_cpu_architecture() == AARCH64:
                processor_arch = 'ARMV80'
            else:
                processor_arch = 'EASYBUILD_GENERIC'
            _log.info("Generic build requested, setting CPU ARCH to %s." % processor_arch)

        # If kokkos_arch was not set...
        elif LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('2Aug2023')):
            # for LAMMPS >= 2Aug2023: use native CPU arch
            # If we specify a CPU arch, Kokkos' CMake will add the correspondent -march and -mtune flags to the
            # compilation line, possibly overriding the ones set by EasyBuild.
            if get_cpu_architecture() == AARCH64 and cuda_pre_13_2:
                processor_arch = self.kokkos_cpu_mapping.get(get_cpu_arch())
            else:
                processor_arch = 'NATIVE'
        else:
            # for old versions: try to auto-detect CPU arch
            warning_msg = "kokkos_arch not set. Trying to auto-detect CPU arch."
            print_warning(warning_msg)

            processor_arch = self.kokkos_cpu_mapping.get(get_cpu_arch())

            if not processor_arch:
                error_msg = "Couldn't determine CPU architecture, you need to set 'kokkos_arch' manually."
                raise EasyBuildError(error_msg)

            print_msg("Determined cpu arch: %s" % processor_arch)

        # arch names changed between some releases :(
        if LooseVersion(self.cur_version) < LooseVersion(translate_lammps_version('29Oct2020')):
            if processor_arch in KOKKOS_LEGACY_ARCH_MAPPING.keys():
                processor_arch = KOKKOS_LEGACY_ARCH_MAPPING[processor_arch]

        # GPU arch
        gpu_arch = None
        if self.cuda:
            # CUDA below
            for cc in sorted(cuda_cc, reverse=True):
                gpu_arch = KOKKOS_GPU_ARCH_TABLE.get(str(cc))
                if gpu_arch:
                    print_warning(
                        "LAMMPS will be built _only_ for the latest CUDA compute capability known to Kokkos: "
                        "%s" % gpu_arch
                    )
                    break
                else:
                    warning_msg = "(%s) GPU ARCH was not found in listed options." % cc
                    print_warning(warning_msg)

            if not gpu_arch:
                error_msg = "Specified GPU ARCH (%s) " % cuda_cc
                error_msg += "was not found in listed options [%s]." % KOKKOS_GPU_ARCH_TABLE
                raise EasyBuildError(error_msg)

        return processor_arch, gpu_arch

    @staticmethod
    def extra_options(**kwargs):
        """Custom easyconfig parameters for LAMMPS"""
        extra_vars = CMakeMake.extra_options()
        extra_vars.update({
            'general_packages': [None, "List of general packages (without prefix PKG_).", MANDATORY],
            'kokkos': [True, "Enable kokkos build.", CUSTOM],
            'kokkos_arch': [None, "Set kokkos processor arch manually, if auto-detection doesn't work.", CUSTOM],
            'user_packages': [None, "List user packages (without prefix PKG_ or USER-PKG_).", CUSTOM],
            'sanity_check_test_inputs': [None, "List of tests for sanity-check.", CUSTOM],
        })
        return extra_vars

    def prepare_step(self, *args, **kwargs):
        """Custom prepare step for LAMMPS."""
        super().prepare_step(*args, **kwargs)

        # version 1.3.2 is used in the test suite to check easyblock can be initialised
        if self.version != '1.3.2':
            # take into account that build directory may not be available (in case of --module-only)
            if self.start_dir and os.path.exists(self.start_dir) and os.listdir(self.start_dir):
                self.cur_version = translate_lammps_version(self.version, path=self.start_dir)
            else:
                self.cur_version = translate_lammps_version(self.version, path=self.installdir)
        else:
            self.cur_version = self.version
        self.ref_version = translate_lammps_version(ref_version)

        self.pkg_prefix = 'PKG_'
        if LooseVersion(self.cur_version) >= LooseVersion(self.ref_version):
            self.pkg_user_prefix = self.pkg_prefix
        else:
            self.pkg_user_prefix = self.pkg_prefix + 'USER-'

        # Prepare KOKKOS_GPU_ARCH_TABLE based on version
        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('29Oct2020')):
            self.kokkos_prefix = 'Kokkos'
        else:
            self.kokkos_prefix = 'KOKKOS'
            # title case GPU arch names
            for cc in list(KOKKOS_GPU_ARCH_TABLE.keys()):
                KOKKOS_GPU_ARCH_TABLE[cc] = KOKKOS_GPU_ARCH_TABLE[cc].title()

        self.kokkos_cpu_mapping = copy.deepcopy(KOKKOS_CPU_MAPPING)
        self.update_kokkos_cpu_mapping()

        # Unset LIBS when using both KOKKOS and CUDA - it will mix lib paths otherwise
        if self.cfg['kokkos'] and self.cuda:
            env.unset_env_vars(['LIBS'])

    def configure_step(self, **kwargs):
        """Custom configuration procedure for LAMMPS."""

        if not get_software_root('VTK'):
            if self.cfg['user_packages']:
                self.cfg['user_packages'] = [x for x in self.cfg['user_packages'] if x != 'VTK']
            # In "recent versions" of LAMMPS there is no distinction
            self.cfg['general_packages'] = [x for x in self.cfg['general_packages'] if x != 'VTK']
        if not get_software_root('ScaFaCoS'):
            if self.cfg['user_packages']:
                self.cfg['user_packages'] = [x for x in self.cfg['user_packages'] if x != 'SCAFACOS']
            # In "recent versions" of LAMMPS there is no distinction
            self.cfg['general_packages'] = [x for x in self.cfg['general_packages'] if x != 'SCAFACOS']

        # list of CUDA compute capabilities to use can be specifed in two ways (where (2) overrules (1)):
        # (1) in the easyconfig file, via the custom cuda_compute_capabilities;
        # (2) in the EasyBuild configuration, via --cuda-compute-capabilities configuration option;
        ec_cuda_cc = self.cfg['cuda_compute_capabilities']
        cfg_cuda_cc = build_option('cuda_compute_capabilities')
        if cfg_cuda_cc and not isinstance(cfg_cuda_cc, list):
            raise EasyBuildError("cuda_compute_capabilities in easyconfig should be provided as list of strings, " +
                                 "(for example ['8.0', '7.5']). Got %s" % cfg_cuda_cc)
        cuda_cc = check_cuda_compute_capabilities(cfg_cuda_cc, ec_cuda_cc, cuda=self.cuda)

        # cmake has its own folder
        self.cfg['srcdir'] = os.path.join(self.start_dir, 'cmake')

        # Enable following packages, if not configured in easyconfig
        if LooseVersion(self.cur_version) >= LooseVersion(self.ref_version):
            default_options = ['BUILD_TOOLS']
        else:
            default_options = ['BUILD_DOC', 'BUILD_EXE', 'BUILD_LIB', 'BUILD_TOOLS']

        for option in default_options:
            if "-D%s=" % option not in self.cfg['configopts']:
                self.cfg.update('configopts', '-D%s=on' % option)

        # don't build docs by default (as they use a venv and pull in deps)
        if "-DBUILD_DOC=" not in self.cfg['configopts']:
            self.cfg.update('configopts', '-DBUILD_DOC=off')

        # enable building of shared libraries, if not specified already via configopts
        if self.cfg['build_shared_libs'] is None and '-DBUILD_SHARED_LIBS=' not in self.cfg['configopts']:
            self.cfg['build_shared_libs'] = True

        # Enable gzip, libpng and libjpeg-turbo support when its included as dependency
        deps = [
            ('gzip', 'GZIP'),
            ('libpng', 'PNG'),
            ('libjpeg-turbo', 'JPEG'),
        ]
        for dep_name, with_name in deps:
            with_opt = '-DWITH_%s=' % with_name
            if with_opt not in self.cfg['configopts']:
                if get_software_root(dep_name):
                    self.cfg.update('configopts', with_opt + 'yes')
                else:
                    self.cfg.update('configopts', with_opt + 'no')

        if get_software_root('MDI'):
            # Disable auto-downloading/building MDI dependency:
            if '-DDOWNLOAD_MDI_DEFAULT=' not in self.cfg['configopts']:
                self.cfg.update('configopts', '-DDOWNLOAD_MDI_DEFAULT=OFF')

        # Disable auto-downloading/building Eigen dependency:
        if '-DDOWNLOAD_EIGEN3=' not in self.cfg['configopts']:
            self.cfg.update('configopts', '-DDOWNLOAD_EIGEN3=no')

        # Compiler complains about 'Eigen3_DIR' not being set, but actually it needs 'EIGEN3_INCLUDE_DIR'.
        # see: https://github.com/lammps/lammps/issues/1110
        # Enable Eigen when its included as dependency dependency:
        eigen_root = get_software_root('Eigen')
        if eigen_root:
            if '-DEIGEN3_INCLUDE_DIR=' not in self.cfg['configopts']:
                self.cfg.update('configopts', '-DEIGEN3_INCLUDE_DIR=%s/include/Eigen' % get_software_root('Eigen'))
            if '-DEigen3_DIR=' not in self.cfg['configopts']:
                self.cfg.update('configopts', '-DEigen3_DIR=%s/share/eigen3/cmake/' % get_software_root('Eigen'))

        # LAMMPS Configuration Options
        # https://docs.lammps.org/Build_basics.html
        # https://docs.lammps.org/Build_settings.html
        # https://docs.lammps.org/Build_package.html
        # https://docs.lammps.org/Build_extras.html
        if self.cfg['general_packages']:
            for package in self.cfg['general_packages']:
                self.cfg.update('configopts', '-D%s%s=on' % (self.pkg_prefix, package))

        if self.cfg['user_packages']:
            for package in self.cfg['user_packages']:
                self.cfg.update('configopts', '-D%s%s=on' % (self.pkg_user_prefix, package))
        # OPT package
        pkg_opt = '-D%sOPT=' % self.pkg_prefix
        if pkg_opt not in self.cfg['configopts']:
            self.cfg.update('configopts', pkg_opt + 'on')

        # MPI/OpenMP
        if self.toolchain.options.get('usempi', None):
            self.cfg.update('configopts', '-DBUILD_MPI=yes')
        if self.toolchain.options.get('openmp', None):
            self.cfg.update('configopts', '-DBUILD_OMP=yes')
            if LooseVersion(self.cur_version) >= LooseVersion(self.ref_version):
                self.cfg.update('configopts', '-D%sOPENMP=on' % self.pkg_user_prefix)
            else:
                self.cfg.update('configopts', '-D%sOMP=on' % self.pkg_user_prefix)

        # FFTW
        if get_software_root("imkl") or get_software_root("FFTW"):
            if '-DFFT=' not in self.cfg['configopts']:
                if get_software_root("imkl"):
                    self.log.info("Using the MKL")
                    self.cfg.update('configopts', '-DFFT=MKL')
                else:
                    self.log.info("Using FFTW")
                    self.cfg.update('configopts', '-DFFT=FFTW3')
            if '-DFFT_PACK=' not in self.cfg['configopts']:
                self.cfg.update('configopts', '-DFFT_PACK=array')

        # check whether CUDA version older than 13.2 is used,
        # since then we need to work around a problem with Arm NEON,
        # see https://github.com/kokkos/kokkos/issues/7483
        cuda_pre_13_2 = False
        if self.cuda:
            cuda_ver = get_software_version('CUDA')
            if cuda_ver:
                cuda_pre_13_2 = LooseVersion(cuda_ver) < '13.2.0'
            else:
                raise EasyBuildError("Could not determine CUDA version!")

        # detect the CPU and GPU architecture (used for Intel and Kokkos packages below)
        processor_arch, gpu_arch = self.get_kokkos_arch(cuda_cc, self.cfg['kokkos_arch'], cuda_pre_13_2=cuda_pre_13_2)

        # INTEL package
        if processor_arch in KOKKOS_INTEL_PACKAGE_ARCH_LIST or \
           (processor_arch == 'NATIVE' and self.kokkos_cpu_mapping.get(get_cpu_arch())
                in KOKKOS_INTEL_PACKAGE_ARCH_LIST):
            # USER-INTEL enables optimizations on Intel processors. GCC has also partial support for some of them.
            pkg_user_intel = '-D%sINTEL=' % self.pkg_user_prefix
            if pkg_user_intel not in self.cfg['configopts']:
                if self.toolchain.comp_family() in [toolchain.GCC, toolchain.INTELCOMP]:
                    self.cfg.update('configopts', pkg_user_intel + 'on')

        # KOKKOS package
        if self.cfg['kokkos']:
            print_msg("Using Kokkos package with arch: CPU - %s, GPU - %s" % (processor_arch, gpu_arch))
            self.cfg.update('configopts', '-D%sKOKKOS=on' % self.pkg_prefix)
            self.cfg.update('configopts', '-D%s_ENABLE_SERIAL=yes' % self.kokkos_prefix)

            if self.toolchain.options.get('openmp', None):
                self.cfg.update('configopts', '-D%s_ENABLE_OPENMP=yes' % self.kokkos_prefix)

            # if KOKKOS and CUDA
            if self.cuda:
                nvcc_wrapper_path = os.path.join(self.start_dir, "lib", "kokkos", "bin", "nvcc_wrapper")
                self.cfg.update('configopts', '-D%s_ENABLE_CUDA=yes' % self.kokkos_prefix)
                if LooseVersion(self.cur_version) >= LooseVersion(self.ref_version):
                    self.cfg.update('configopts', '-D%s_ARCH_%s=yes' % (self.kokkos_prefix, processor_arch))

                    # disable ARM NEON in Kokkos when building on Arm with CUDA < 13.2,
                    # to work around build errors like ".../arm_neon.h(46): error: identifier";
                    # See https://github.com/kokkos/kokkos/issues/7483
                    if get_cpu_architecture() == AARCH64 and cuda_pre_13_2:
                        self.cfg.update('configopts', '-D%s_ARCH_ARM_NEON=no' % self.kokkos_prefix)

                    self.cfg.update('configopts', '-D%s_ARCH_%s=yes' % (self.kokkos_prefix, gpu_arch))
                else:
                    # Older versions of Kokkos required us to tweak the C++ compiler
                    self.cfg.update('configopts', '-DCMAKE_CXX_COMPILER="%s"' % nvcc_wrapper_path)
                    self.cfg.update('configopts', '-DCMAKE_CXX_FLAGS="-ccbin $CXX $CXXFLAGS"')
                    self.cfg.update('configopts', '-D%s_ARCH="%s;%s"' % (self.kokkos_prefix, processor_arch, gpu_arch))

                # add -march option with +nosimd to $CXXFLAGS to disable ARM NEON when building on Arm with CUDA < 13.2,
                # and patch Kokkos script to inject +nosimd to the -march option it adds;
                # to work around build errors like ".../arm_neon.h(46): error: identifier";
                # See https://github.com/kokkos/kokkos/issues/7483
                if get_cpu_architecture() == AARCH64 and cuda_pre_13_2:
                    if build_option('optarch') == OPTARCH_GENERIC:
                        march_flag = 'armv8-a+nosimd'
                    else:
                        cpu_arch = get_cpu_arch()
                        if cpu_arch in self.aarch64_march_mapping:
                            march_flag = self.aarch64_march_mapping[cpu_arch]
                            # for some LAMMPS versions we can't use ARMV9-A as target architecture yet,
                            # because the SVE2 it implies leads to trouble
                            if march_flag == 'armv9-a' and any(self.version.startswith(x) for x in ['22Jul2025']):
                                march_flag = 'armv8.4-a'

                            march_flag += '+nosimd'
                        else:
                            error_msg = "Specified CPU ARCH (%s) " % cpu_arch
                            error_msg += "was not found in listed options [%s]." % self.aarch64_march_mapping
                            raise EasyBuildError(error_msg)

                    # add -march option determined above in addition to -mcpu=native in $CXXFLAGS,
                    # to take control of the target architecture;
                    # if -mcpu is used in conjunction with -march (or -mtune),
                    # those options take precedence over the appropriate part of this option;
                    # see also https://gcc.gnu.org/onlinedocs/gcc/AArch64-Options.html
                    orig_cxxflags = os.getenv('CXXFLAGS', '')

                    # strip out -mcpu=native from $CXXFLAGS, since that will clash with the -march flag being added,
                    # resulting in warnings like "switch '-mcpu=...' conflicts with '-march=...' switch
                    cxxflags = orig_cxxflags.replace('-mcpu=native', '')

                    # add -march flag determined above to $CXXFLAGS
                    cxxflags += ' -march=' + march_flag

                    env.setvar('CXXFLAGS', cxxflags)
                    self.log.info(f'Modified $CXXFLAGS to disable Arm NEON: "{cxxflags}" (was: "{orig_cxxflags}")')

                    # patch lib/kokkos/cmake/kokkos_arch.cmake to append +nosimd to all '-march=armv.*' entries;
                    # this is necessary to avoid that an -march option that is added by Kokkos overrules
                    # what we added to $CXXFLAGS above
                    kokkos_arch_cmake = os.path.join('lib', 'kokkos', 'cmake', 'kokkos_arch.cmake')
                    apply_regex_substitutions(kokkos_arch_cmake, [(r'-march=(armv[^\s]+)', r'-march=\1+nosimd')])
            else:
                if LooseVersion(self.cur_version) >= LooseVersion(self.ref_version):
                    self.cfg.update('configopts', '-D%s_ARCH_%s=yes' % (self.kokkos_prefix, processor_arch))
                else:
                    self.cfg.update('configopts', '-D%s_ARCH="%s"' % (self.kokkos_prefix, processor_arch))

            # Selection of the FFT library for KOKKOS (available since version 29Aug2024)
            # See: https://docs.lammps.org/Build_settings.html#fft-library
            #      https://docs.lammps.org/Build_extras.html#kokkos
            # For the sake of performance, do not use internal KISS FFT library, if possible
            if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('29Aug2024')):
                if self.cuda:
                    self.cfg.update('configopts', '-DFFT_KOKKOS=CUFFT')
                else:
                    if get_software_root("imkl"):
                        self.cfg.update('configopts', '-DFFT_KOKKOS=MKL')
                    elif get_software_root("FFTW"):
                        self.cfg.update('configopts', '-DFFT_KOKKOS=FFTW3')

        # GPU package (cannot be built with KOKKOS+CUDA)
        elif self.cuda:
            print_msg("Using GPU package (not Kokkos) with arch: CPU - %s, GPU - %s" % (processor_arch, gpu_arch))
            self.cfg.update('configopts', '-D%sGPU=on' % self.pkg_prefix)
            self.cfg.update('configopts', '-DGPU_API=cuda')
            self.cfg.update('configopts', '-DGPU_ARCH=%s' % get_cuda_gpu_arch(cuda_cc))

        # Make sure that all libraries end up in the same folder (python libs seem to default to lib, everything else
        # to lib64)
        self.cfg.update('configopts', '-DCMAKE_INSTALL_LIBDIR=lib')

        # Python interface
        # avoid that pip (ab)uses $HOME/.cache/pip
        # cfr. https://pip.pypa.io/en/stable/reference/pip_install/#caching
        env.setvar('XDG_CACHE_HOME', tempfile.gettempdir())
        self.log.info("Using %s as pip cache directory", os.environ['XDG_CACHE_HOME'])

        # Make sure it uses the Python we want
        python_dir = get_software_root('Python')
        if python_dir:
            # Find the Python .so lib
            cmd = 'python -c "import sysconfig; print(sysconfig.get_config_var(\'LDLIBRARY\'))"'
            res = run_shell_cmd(cmd, hidden=True)
            if not res.output:
                raise EasyBuildError("Failed to determine Python .so library: %s", res.output)
            python_lib_path = glob.glob(os.path.join(python_dir, 'lib*', res.output.strip()))[0]
            if not python_lib_path:
                raise EasyBuildError("Could not find path to Python .so library: %s", res.output)
            # and the path to the Python include folder
            cmd = 'python -c "import sysconfig; print(sysconfig.get_config_var(\'INCLUDEPY\'))"'
            res = run_shell_cmd(cmd, hidden=True)
            if not res.output:
                raise EasyBuildError("Failed to determine Python include dir: %s", res.output)
            python_include_dir = res.output.strip()

            # Whether you need one or the other of the options below depends on the version of CMake and LAMMPS
            # Rather than figure this out, use both (and one will be ignored)
            self.cfg.update('configopts', '-DPython_EXECUTABLE=%s/bin/python' % python_dir)
            self.cfg.update('configopts', '-DPYTHON_EXECUTABLE=%s/bin/python' % python_dir)

            # Older LAMMPS need more hints to get things right as they use deprecated CMake packages
            self.cfg.update('configopts', '-DPYTHON_LIBRARY=%s' % python_lib_path)
            self.cfg.update('configopts', '-DPYTHON_INCLUDE_DIR=%s' % python_include_dir)
        else:
            raise EasyBuildError("Expected to find a Python dependency as sanity check commands rely on it!")

        # Testing (PyYAML must be installed), only for version >= 29Aug2024_update2
        if self.cfg['runtest'] is None or self.cfg['runtest']:
            if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('29Aug2024_update2')):
                # Testing of KOKKOS+CUDA builds does not work for version < 22Jul2025
                # See: https://github.com/lammps/lammps/issues/405
                if LooseVersion(self.cur_version) < LooseVersion(translate_lammps_version('22Jul2025')) \
                        and self.cfg['kokkos'] and self.cuda:
                    print_warning("Skipping tests: KOKKOS+CUDA builds have broken testing in LAMMPS < 22Jul2025.")
                    self.cfg['runtest'] = False
                else:
                    self.cfg['runtest'] = True
                    if 'PyYAML' not in (dep['name'] for dep in self.cfg.builddependencies()):
                        raise EasyBuildError("PyYAML not included as build dependency: cannot run tests.")
                    self.cfg.update('configopts', '-DENABLE_TESTING=on')
            else:
                self.cfg['runtest'] = False

        # For crosscompiling LAMMPS with CUDA:
        # - CUDA stubs need to be explicitly added to the linker
        # - libcuda.so needs to be added to LD_PRELOAD
        if self.cuda and not self.nvidia_gpu_found:

            # we need to make sure that the path to the CUDA stub libraries is found when linking
            # but does not get baked into the RPATH section so they will be used at runtime,
            # so we use -rpath-link (as opposed to -rpath)
            if self.toolchain.use_rpath:
                cuda_root = get_software_root('CUDA')
                self.cfg.update('configopts', f'-DCMAKE_EXE_LINKER_FLAGS=-Wl,-rpath-link,{cuda_root}/lib/stubs')

            ld_preload = get_ld_preload_value_cuda_stubs()
            env.setvar('LD_PRELOAD', ld_preload)
            msg = "Cross-compiling NVIDIA GPU build on CPU-only system, "
            msg += f"so $LD_PRELOAD updated to include CUDA stub libraries: {ld_preload}"
            self.log.info(msg)

        return super().configure_step()

    def install_step(self):
        """Install LAMMPS and examples/potentials."""
        super().install_step()

        # Copy LICENSE and version file so these can be used with `--module-only`
        version_file = os.path.join(self.start_dir, 'src', 'version.h')
        copy_file(version_file, os.path.join(self.installdir, 'src', 'version.h'))
        license_file = os.path.join(self.start_dir, 'LICENSE')
        copy_file(license_file, os.path.join(self.installdir, 'LICENSE'))

        # Copy over the examples so we can repeat the sanity check
        # (some symlinks may be broken)
        examples_dir = os.path.join(self.start_dir, 'examples')
        copy_dir(examples_dir, os.path.join(self.installdir, 'examples'), symlinks=True)
        potentials_dir = os.path.join(self.start_dir, 'potentials')
        copy_dir(potentials_dir, os.path.join(self.installdir, 'potentials'))

        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('2Aug2023')):
            # From ver 2Aug2023:
            # "make install in a CMake based installation will no longer install
            # the LAMMPS python module. make install-python can be used for that"
            # https://github.com/lammps/lammps/releases/tag/stable_2Aug2023
            pyshortver = '.'.join(get_software_version('Python').split('.')[:2])
            site_packages = os.path.join(self.installdir, 'lib', 'python%s' % pyshortver, 'site-packages')

            mkdir(site_packages, parents=True)

            self.lammpsdir = self.start_dir
            self.python_dir = os.path.join(self.lammpsdir, 'python')

            # The -i flag is added through a patch to the lammps source file python/install.py
            # This patch is necessary because the current lammps only allows
            # the lammps python package to be installed system-wide or in user site-packages
            cmd = 'python %(python_dir)s/install.py -p %(python_dir)s/lammps \
                   -l %(builddir)s/easybuild_obj/liblammps.so \
                   -v %(lammpsdir)s/src/version.h -w %(builddir)s/easybuild_obj -i %(site_packages)s' % {
                'python_dir': self.python_dir,
                'builddir': self.builddir,
                'lammpsdir': self.lammpsdir,
                'site_packages': site_packages,
            }

            set_py_env_vars(self.log)
            run_shell_cmd(cmd)

    def test_step(self):
        """Filter the ctests that should be run"""
        # add flags to test_cmd to ignore some tests
        if self.cfg.get('runtest') is True and not self.cfg.get('test_cmd'):
            test_cmd = 'ctest'
            if LooseVersion(self.cmake_version) >= '3.17.0':
                test_cmd += ' --no-tests=error'
            skipped_tests = "TestMliapPyUnified|AtomicPairStyle:meam_spline|KSpaceStyle:scafacos.*"
            if self.cuda and not self.nvidia_gpu_found:
                # these tests require libcuda.so that is *not* a stub, so skip them
                skipped_tests += "|LibraryOpen|LibraryProperties|LammpsClass|NeighborClass"

            # avoid that too many tests are run in parallel, only use half the available cores
            n_cores = max(1, self.cfg.parallel // 2)
            test_cmd += f" -j {n_cores}"

            test_cmd += f' -LE unstable -E "{skipped_tests}"'
            self.log.debug(f"Running tests using test_cmd = '{test_cmd}' as test_cmd")
            self.cfg['test_cmd'] = test_cmd

            # allow oversubscription of cores while running tests
            openmpi_ver = get_software_version('OpenMPI')
            if openmpi_ver:
                if LooseVersion(openmpi_ver) >= '5.0':
                    env.setvar('PRTE_MCA_rmaps_default_mapping_policy', ':oversubscribe')
                else:
                    env.setvar('OMPI_MCA_rmaps_base_oversubscribe', '1')

        super().test_step()

    def sanity_check_step(self, *args, **kwargs):
        """Run custom sanity checks for LAMMPS files, dirs and commands."""

        # Set cur_version when running --sanity-check-only
        if self.cur_version is None:
            self.cur_version = translate_lammps_version(self.version, path=self.installdir)

        # Test some LAMMPS examples
        # Output files need to go somewhere (and has to work for --module-only as well)
        execution_dir = tempfile.mkdtemp()

        if self.cfg['sanity_check_test_inputs']:
            sanity_check_test_inputs = self.cfg['sanity_check_test_inputs']
        else:
            sanity_check_test_inputs = [
                'atm', 'balance', 'colloid', 'crack', 'dipole', 'friction',
                'hugoniostat', 'indent', 'melt', 'min', 'msst',
                'nemd', 'obstacle', 'pour', 'voronoi',
            ]

        test_paths = [
            # Examples are part of the install with paths like (installdir)/examples/filename/in.filename
            os.path.join(self.installdir, "examples", "%s" % check_file, "in.%s" % check_file)
            # create path for every file in sanity_check_test_inputs
            for check_file in sanity_check_test_inputs
        ]

        if LooseVersion(self.version) >= LooseVersion('30Sep2026'):
            shock_examples_path = os.path.join(self.installdir, "examples", "PACKAGES", "shock")
            msst_test_path = os.path.join(shock_examples_path, "msst", "in.msst")
            sanity_check_test_inputs_shock = [
                os.path.join(shock_examples_path, "hugonoistat", "in.hugoniostat"),
                msst_test_path,
            ]
            test_paths.extend(sanity_check_test_inputs_shock)
        else:
            msst_test_path = os.path.join(self.installdir, "examples", "msst", "in.msst")

        custom_commands = [
            # LAMMPS test - you need to call specific test file on path
            'from lammps import lammps; l=lammps(); l.file("%s")' % check_file
            # And this should be done for every file specified above
            for check_file in test_paths
            # Double check if test exists for this may differ between LAMMPS versions
            # This does not cause a failure but the test to hang indefinitely if the file does not exist
            # See https://github.com/lammps/lammps/issues/5248
            if os.path.isfile(check_file)
        ]

        # check if a GPU is available for tests
        run_gpu_tests = False
        if self.cuda:
            if not which('nvidia-smi', on_error=IGNORE):
                print_warning('Could not find nvidia-smi. Assuming a system without GPUs and skipping GPU tests!')
            elif os.environ.get('CUDA_VISIBLE_DEVICES') == '-1':
                print_warning('GPUs explicitely disabled via CUDA_VISIBLE_DEVICES. Skipping GPU tests!')
            else:
                run_gpu_tests = True

        # add accelerator-specific tests
        # INTEL package - it requires mpi4py - run only for updated easyconfigs >= 29Aug2024
        # If msst_test_path is not a valid path the test will hang indefinitely
        # See https://github.com/lammps/lammps/issues/5248
        if 'msst' in sanity_check_test_inputs and os.path.isfile(msst_test_path):
            if LooseVersion(self.version) >= LooseVersion('29Aug2024'):
                custom_commands.append(
                    'from lammps import lammps; '
                    'l=lammps(cmdargs=["-sf", "intel"]).file("%s") '
                    'if "INTEL" in lammps().installed_packages else None' %
                    msst_test_path
                )
            if self.cfg['kokkos']:  # KOKKOS package
                if self.cuda:
                    if run_gpu_tests:
                        custom_commands.append(
                            'from lammps import lammps; l=lammps(cmdargs=["-sf", "kk", "-k", "on", "g", "1"]); '
                            'l.file("%s")' % msst_test_path
                        )
                else:  # CPU only
                    custom_commands.append(
                        'from lammps import lammps; l=lammps(cmdargs=["-sf", "kk", "-k", "on"]); '
                        'l.file("%s")' % msst_test_path
                    )
            elif run_gpu_tests:  # GPU package
                custom_commands.append(
                    'from lammps import lammps; l=lammps(cmdargs=["-sf", "gpu", "-pk", "gpu", "1"]); '
                    'l.file("%s")' % msst_test_path
                )
            if self.toolchain.options.get('openmp', None):  # OPENMP package
                custom_commands.append(
                    'from lammps import lammps; l=lammps(cmdargs=["-sf", "omp", "-pk", "omp", "2"]); '
                    'l.file("%s")' % msst_test_path
                )
            # OPT package
            custom_commands.append(
                'from lammps import lammps; l=lammps(cmdargs=["-sf", "opt"]); '
                'l.file("%s")' % msst_test_path
            )

        # mpirun command needs an l.finalize() in the sanity check from LAMMPS 29Sep2021
        # This is actually not needed if mpi4py is installed, and can cause a crash in version 2025+
        if LooseVersion(self.cur_version) >= LooseVersion(translate_lammps_version('29Sep2021')) and \
           LooseVersion(self.cur_version) < LooseVersion(translate_lammps_version('22Jul2025')):
            custom_commands = [cmd + '; l.finalize() if l else None' for cmd in custom_commands]

        custom_commands = [f"python -c '{cmd}'" for cmd in custom_commands]

        # Execute sanity check commands within an initialized MPI in MPI enabled toolchains
        if self.toolchain.options.get('usempi', None):
            # use up to 4 cores, to speed up tests
            test_core_cnt = min(self.cfg.parallel, get_avail_core_count(), 4)
            self.log.info("Using %s cores for the MPI tests" % test_core_cnt)
            custom_commands = [self.toolchain.mpi_cmd_for(cmd, test_core_cnt) for cmd in custom_commands]

        # When crosscompiling LAMMPS with CUDA the build and testing require $LD_PRELOAD being set.
        # During testing I found that $LD_PRELOAD was not picked up in the environment.
        # It has to be explicitly set in the command.
        if self.cuda and not self.nvidia_gpu_found:
            ld_preload = get_ld_preload_value_cuda_stubs()
            custom_commands = [f'LD_PRELOAD="{ld_preload}" {cmd}' for cmd in custom_commands]

        custom_commands = [f"cd {execution_dir} && {cmd}" for cmd in custom_commands]

        openmpi_ver = get_software_version('OpenMPI')
        if openmpi_ver:
            if LooseVersion(openmpi_ver) >= '5.0':
                set_env_var_cmd = "export PRTE_MCA_rmaps_default_mapping_policy=':oversubscribe'"
            else:
                set_env_var_cmd = "export OMPI_MCA_rmaps_base_oversubscribe=1"

            custom_commands = [f"{set_env_var_cmd} && {cmd}" for cmd in custom_commands]

        shlib_ext = get_shared_lib_ext()
        custom_paths = {
            'files': [
                os.path.join('bin', 'lmp'),
                os.path.join('include', 'lammps', 'library.h'),
                os.path.join('lib', 'liblammps.%s' % shlib_ext),
            ],
            'dirs': [],
        }

        python = get_software_version('Python')
        if python:
            pyshortver = '.'.join(get_software_version('Python').split('.')[:2])
            pythonpath = os.path.join('lib', 'python%s' % pyshortver, 'site-packages')
            custom_paths['dirs'].append(pythonpath)

        return super().sanity_check_step(custom_commands=custom_commands, custom_paths=custom_paths)


def get_cuda_gpu_arch(cuda_cc):
    """Return CUDA gpu ARCH in LAMMPS required format. Example: 'sm_32' """
    # Get largest cuda supported
    return 'sm_%s' % str(sorted(cuda_cc, reverse=True)[0]).replace(".", "")


def check_cuda_compute_capabilities(cfg_cuda_cc, ec_cuda_cc, cuda=None):
    """
    Checks if cuda-compute-capabilities is set and prints warning if it gets declared on multiple places.

    :param cfg_cuda_cc: cuda-compute-capabilities from cli config
    :param ec_cuda_cc: cuda-compute-capabilities from easyconfig
    :param cuda: boolean to check if cuda should be enabled or not
    :return: returns preferred cuda-compute-capabilities
    """

    if cuda is None or not isinstance(cuda, bool):
        cuda = get_software_root('CUDA')

    cuda_cc = cfg_cuda_cc or ec_cuda_cc or []

    if cuda:
        if cfg_cuda_cc and ec_cuda_cc:
            warning_msg = "cuda_compute_capabilities specified in easyconfig (%s)" % ec_cuda_cc
            warning_msg += " are overruled by "
            warning_msg += "--cuda-compute-capabilities configuration option (%s)" % cfg_cuda_cc
            print_warning(warning_msg)
        elif not cuda_cc:
            error_msg = "No CUDA compute capabilities specified.\nTo build LAMMPS with Cuda you need to use"
            error_msg += "the --cuda-compute-capabilities configuration option or the cuda_compute_capabilities "
            error_msg += "easyconfig parameter to specify a list of CUDA compute capabilities to compile with."
            raise EasyBuildError(error_msg)

    elif cuda_cc:
        warning_msg = "Missing CUDA package (in dependencies), "
        warning_msg += "but 'cuda_compute_capabilities' option was specified."
        print_warning(warning_msg)

    return cuda_cc


def get_cpu_arch():
    """
    Checks for CPU architecture via archspec library.
    https://github.com/archspec/archspec
    Archspec should be bundled as build-dependency to determine CPU arch.
    It can't be called directly in code because it gets available only after prepare_step.

    :return: returns detected cpu architecture
    """
    res = run_shell_cmd("python -c 'from archspec.cpu import host; print(host())'")
    if res.exit_code:
        raise EasyBuildError("Failed to determine CPU architecture: %s", res.output)
    return res.output.strip()
