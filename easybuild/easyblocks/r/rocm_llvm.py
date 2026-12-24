# -*- coding: utf-8 -*-
##
# Copyright 2009-2026 Ghent University
#
# This file is part of EasyBuild,
# originally created by the HPC team of Ghent University (http://ugent.be/hpc/en),
# with support of Ghent University (http://ugent.be/hpc),
# the Flemish Supercomputer Centre (VSC) (https://www.vscentrum.be),
# Flemish Research Foundation (FWO) (http://www.fwo.be/en)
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
EasyBuild support for building and installing ROCm-LLVM, AMD's fork of the LLVM compiler infrastructure.

@author: Bob Dröge (University of Groningen)
@author: Jan Andre Reuter (jan@zyten.de)
"""
import glob
import os
from tempfile import mkdtemp

from easybuild.tools import LooseVersion
from easybuild.easyblocks.llvm import EB_LLVM, BUILD_TARGET_AMDGPU, BUILD_TARGET_NVPTX, RUNTIME_TARGET_AMDGPU
from easybuild.tools.filetools import apply_regex_substitutions, remove_dir, which, copy_file, write_file
from easybuild.tools.build_log import EasyBuildError
from easybuild.tools.config import build_option
from easybuild.tools.run import run_shell_cmd


# Minimal OpenMP offload program; without system headers, so it only depends on the installed compiler and runtimes
OFFLOAD_MINIMAL_C_EXAMPLE = """
int main(void) {
    int sum = 0;
    #pragma omp target teams distribute parallel for reduction(+:sum) map(tofrom: sum)
    for (int i = 0; i < 1000; i++) sum += i;
    return sum != 499500;
}
"""


class EB_ROCm_minus_LLVM(EB_LLVM):
    """
    Support for building the ROCm-LLVM compilers with some modifications on top of the LLVM easyblock.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Path where the CMakeLists.txt of the 'amdllvm' tool is copied to
        self.amdllvm_cmakelists_copy_path = None
        # Whether the build targets (incl. GPU offload targets) were determined already
        self.build_targets_configured = False

    def _configure_general_build(self):
        super(EB_ROCm_minus_LLVM, self)._configure_general_build()

        cmake_opts = {
            'LLVM_ENABLE_PER_TARGET_RUNTIME_DIR': 'ON',
            'CLANG_DEFAULT_RTLIB': 'compiler-rt',
            'CLANG_DEFAULT_UNWINDLIB': 'libgcc',
            'DEFAULT_ROCM_PATH': self.installdir,
            'LIBOMP_COPY_EXPORTS': 'OFF',
            'CLANG_ENABLE_AMDCLANG': 'ON',
        }

        # Device-libs have to be built in one of two (mutually exclusive) ways:
        # - in-tree, via LLVM_EXTERNAL_PROJECTS. This is always the case for LLVM < 22, and also when no
        #   openmp/offload runtime is built (e.g. for the component that provides comgr, which needs device-libs).
        # - as an ExternalProject from llvm/runtimes/CMakeLists.txt, which is triggered by defining
        #   LIBOMPTARGET_EXTERNAL_PROJECT_ROCM_DEVICE_LIBS_PATH. This is used for LLVM >= 22 with openmp/offload.
        # The latter is the newer approach, so we switch to that for LLVM versions that are capable of using it
        omp_runtimes = 'openmp' in self.final_runtimes or 'offload' in self.final_runtimes
        device_libs_in_tree = LooseVersion(self.version) < LooseVersion('22') or not omp_runtimes
        device_libs_src = os.path.join(self.llvm_src_dir, 'amd', 'device-libs')
        if device_libs_in_tree:
            cmake_opts['LLVM_EXTERNAL_PROJECTS'] = '"device-libs"'
            cmake_opts['LLVM_EXTERNAL_DEVICE_LIBS_SOURCE_DIR'] = device_libs_src
        else:
            cmake_opts['LIBOMPTARGET_EXTERNAL_PROJECT_ROCM_DEVICE_LIBS_PATH'] = device_libs_src

        if LooseVersion(self.version) >= LooseVersion('22') and omp_runtimes:
            # The offload runtime builds its own copy of ROCR-Runtime (as an ExternalProject, using the unified
            # ROCr/thunk sources from rocm-systems). Both ROCm 7.2.3+ and ROCm 10.0+ use rocm-systems for this.
            # The rocm-systems sources are extracted next to the sources of this component by the Bundle
            rocm_systems_matches = glob.glob(os.path.join(self.start_dir, '..', 'rocm-systems-*'))
            if len(rocm_systems_matches) == 1:
                unified_rocr_path = os.path.join(rocm_systems_matches[0], 'projects', 'rocr-runtime')
                cmake_opts.update({
                    'OFFLOAD_EXTERNAL_PROJECT_UNIFIED_ROCR': 'ON',
                    'LIBOMPTARGET_EXTERNAL_PROJECT_HSA_PATH': unified_rocr_path,
                })
            elif not build_option('extended_dry_run'):
                raise EasyBuildError("Expected exactly one 'rocm-systems-*' directory next to %s (needed to build "
                                     "ROCR-Runtime for the offload runtime), but found: %s",
                                     self.start_dir, rocm_systems_matches)
        self._cmakeopts.update(cmake_opts)

        amd_gfx_list = build_option('amdgcn_capabilities', default=[])
        if not amd_gfx_list and 'amdgcn_capabilities' in self.cfg:
            amd_gfx_list = self.cfg['amdgcn_capabilities']
        if not amd_gfx_list and 'AMDGCN_CAPABILITIES' in os.environ:
            amd_gfx_list = os.environ.get('AMDGCN_CAPABILITIES').split(',')
        if not amd_gfx_list:
            raise EasyBuildError("Expected amdgcn_capabilities to be set to build this EasyConfig. "
                                 "Please specify either --amdgcn-capabilities, or set amdgcn_capabilities "
                                 "in the EasyConfig!")
        if LooseVersion('19') <= LooseVersion(self.version) < LooseVersion('20'):
            self.general_opts['LIBOMPTARGET_AMDGCN_GFXLIST'] = self.list_to_cmake_arg(amd_gfx_list)

        # If, for some reason, AMDGPU is missing from LLVM_TARGETS_TO_BUILD, ensure that it is added.
        # If it is missing, the build will fail later on, as the target is expected to exist.
        if BUILD_TARGET_AMDGPU not in self._cmakeopts['LLVM_TARGETS_TO_BUILD']:
            if not self._cmakeopts['LLVM_TARGETS_TO_BUILD'][-1] == ";":
                self._cmakeopts['LLVM_TARGETS_TO_BUILD'] += ";"
            self._cmakeopts['LLVM_TARGETS_TO_BUILD'] += 'AMDGPU'

        if device_libs_in_tree:
            # Device-libs are built in-tree, so tell the runtimes where to find them
            intermediate_stage_dir = self.llvm_obj_dir_stage2 if self.cfg['bootstrap'] else self.llvm_obj_dir_stage1
            self.runtimes_cmake_args['AMDDeviceLibs_DIR'] = os.path.join(
                intermediate_stage_dir, 'tools', 'device-libs', 'lib64', 'cmake', 'AMDDeviceLibs'
            )

        self._add_cmake_runtime_args()

    def configure_step(self):
        # the openmp component uses the same build dirs, so we need to remove them to make
        # sure that we start with clean ones
        if os.path.exists(os.path.join(self.builddir, 'llvm.obj.1', 'CMakeCache.txt')):
            remove_dir(os.path.join(self.builddir, 'llvm.obj.1'))
            remove_dir(os.path.join(self.builddir, 'llvm.obj.2'))
            remove_dir(os.path.join(self.builddir, 'llvm.obj.3'))
        super(EB_ROCm_minus_LLVM, self).configure_step()

        if 'openmp' in self.final_projects:
            # fix path to include dir for omp.h:
            omp_header_regex = [(r'\${CMAKE_BINARY_DIR}/projects/openmp/runtime/src',
                                '${CMAKE_BINARY_DIR}/../../projects/openmp/runtime/src')]
            apply_regex_substitutions(os.path.join(self.llvm_src_dir, 'offload', 'DeviceRTL', 'CMakeLists.txt'),
                                      omp_header_regex)

        # ROCm hardcodes the path to the just built Clang. This interferes with our RPATH wrappers.
        # Therefore, patch hardcoded CMAKE_CXX_COMPILER to use our wrappers, if rpath wrapping is enabled.
        # Do NOT simply unset CMAKE_CXX_COMPILER, or else GCC might be picked up if bootstrap is disabled,
        # conflicting with using `-stdlib=libc++`
        if build_option('rpath') and LooseVersion(self.version) < '20':
            self._prepare_runtimes_rpath_wrappers(self.llvm_obj_dir_stage1)
            amdllvm_cmakelists = os.path.join(self.llvm_src_dir, 'clang-tools-extra', 'amdllvm', 'CMakeLists.txt')
            # Copy the original CMakeLists.txt, so that we can restore it in following stages
            tmpdir = mkdtemp("amdllvm-cmakelists-txt-store")
            self.amdllvm_cmakelists_copy_path = f"{tmpdir}/CMakeLists.txt"
            copy_file(amdllvm_cmakelists, self.amdllvm_cmakelists_copy_path)
            mock_clangxx = which('clang++')
            apply_regex_substitutions(amdllvm_cmakelists,
                                      [(r'set\(CMAKE_CXX_COMPILER ${CMAKE_BINARY_DIR}/bin/clang\+\+\)',
                                        'set(CMAKE_CXX_COMPILER %s)' % mock_clangxx)])

    def build_with_prev_stage(self, prev_dir, stage_dir):
        # Similar handling to case above, just for multi-stage build.
        # Here, we need to create mock wrappers ourselves, as call to LLVM build will start the build process.
        if build_option('rpath') and LooseVersion(self.version) < '20':
            self._prepare_runtimes_rpath_wrappers(stage_dir)
            mock_clangxx = which('clang++')
            # Restore the original file, so that we can replace the Clang with the current stages Clang
            amdllvm_cmakelists = os.path.join(self.llvm_src_dir, 'clang-tools-extra', 'amdllvm', 'CMakeLists.txt')
            copy_file(self.amdllvm_cmakelists_copy_path, amdllvm_cmakelists)
            apply_regex_substitutions(amdllvm_cmakelists,
                                      [(r'set\(CMAKE_CXX_COMPILER ${CMAKE_BINARY_DIR}/bin/clang\+\+\)',
                                        'set(CMAKE_CXX_COMPILER %s)' % mock_clangxx)])

        super(EB_ROCm_minus_LLVM, self).build_with_prev_stage(prev_dir, stage_dir)

    def _configure_final_build(self):
        super(EB_ROCm_minus_LLVM, self)._configure_final_build()
        self._cmakeopts.update({
            'LIBOMP_OMPD_SUPPORT': 'ON',
            # Explicitly disable LIBOMPTARGET_FORCE_DLOPEN_LIBHSA, as this breaks the offload build with OMPT
            # otherwise.
            'LIBOMPTARGET_FORCE_DLOPEN_LIBHSA': 'OFF',
        })
        # Use the same per-target install layout for the device runtimes (lib/<triple>/) as for the host runtimes
        # (see LLVM_ENABLE_PER_TARGET_RUNTIME_DIR in _configure_general_build). Only needed in the final stage,
        # which is the only one that builds the runtimes for the device targets.
        if LooseVersion(self.version) >= LooseVersion('22') and self.amdgpu_target_cond:
            self._cmakeopts[f'RUNTIMES_{RUNTIME_TARGET_AMDGPU}_LLVM_ENABLE_PER_TARGET_RUNTIME_DIR'] = 'ON'
        self._configure_general_build()

    def _configure_build_targets(self):
        """
        Determine the build targets; the NVPTX target is only built for ROCm-LLVM if explicitly requested.

        AMD does not build or test NVPTX offloading in its LLVM fork, so do not enable it just because
        CUDA compute capabilities are configured for the site. To enable it, set build_target_nvptx to True,
        or include 'NVPTX' or 'all' in build_targets.
        """
        build_targets = self.cfg['build_targets'] or []
        nvptx_in_build_targets = BUILD_TARGET_NVPTX in build_targets or 'all' in build_targets
        if self.cfg['build_target_nvptx'] is None and not nvptx_in_build_targets:
            self.log.info("NVPTX target not explicitly requested, disabling it for ROCm-LLVM")
            self.cfg['build_target_nvptx'] = False
        super()._configure_build_targets()
        self.build_targets_configured = True

    def _sanity_check_offload_compile(self):
        """
        Compile and link a minimal OpenMP offload program for each GPU architecture of the offload targets built.

        Checking for the presence of the device runtime is not sufficient: it may not link (as with NVPTX in the
        LLVM 19 based ROCm-LLVM). The program is not run, as build hosts usually do not have a matching GPU.
        """
        offload_archs = []
        if self.amdgpu_target_cond:
            if self.amd_gfx:
                offload_archs.extend(self.amd_gfx)
            else:
                self.log.info("Skipping AMDGPU offload compile check, no AMD GPU architectures configured")
        if self.nvptx_target_cond and self.cuda_cc:
            # compiling for NVPTX requires ptxas and nvlink from the CUDA toolkit, which is not a dependency
            if which('ptxas') and which('nvlink'):
                offload_archs.extend('sm_' + cc for cc in self.cuda_cc)
            else:
                self.log.info("Skipping NVPTX offload compile check, ptxas and/or nvlink not found")

        if not offload_archs:
            return

        tmpdir = mkdtemp()
        write_file(os.path.join(tmpdir, 'offload.c'), OFFLOAD_MINIMAL_C_EXAMPLE)
        for offload_arch in offload_archs:
            cmd = f"cd {tmpdir} && clang -fopenmp --offload-arch={offload_arch} offload.c -o offload_{offload_arch}"
            res = run_shell_cmd(cmd, fail_on_error=False)
            if res.exit_code != 0:
                raise EasyBuildError("Failed to compile an OpenMP offload program for %s: %s",
                                     offload_arch, res.output)
            self.log.info("OpenMP offload compile check for %s passed", offload_arch)

    def sanity_check_step(self, *args, **kwargs):
        """Sanity check of the LLVM easyblock, and an OpenMP offload compile check if offloading was built."""
        if not self.build_targets_configured:
            # when running with --module-only or --sanity-check-only the configure step was skipped,
            # and the LLVM easyblock assumes that no GPU targets were built
            self._configure_build_targets()

        if self.cfg['build_openmp'] and self.cfg['build_openmp_offload']:
            self.sanity_check_load_module(extra_modules=kwargs.get('extra_modules'))
            self._sanity_check_offload_compile()

        return super().sanity_check_step(*args, **kwargs)
