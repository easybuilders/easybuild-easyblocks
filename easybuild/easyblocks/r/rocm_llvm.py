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
from easybuild.easyblocks.llvm import EB_LLVM, BUILD_TARGET_AMDGPU
from easybuild.tools.filetools import apply_regex_substitutions, move_file, remove_dir, which, copy_file
from easybuild.tools.build_log import EasyBuildError
from easybuild.tools.config import build_option


class EB_ROCm_minus_LLVM(EB_LLVM):
    """
    Support for building the ROCm-LLVM compilers with some modifications on top of the LLVM easyblock.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Path where the CMakeLists.txt of the 'amdllvm' tool is copied to
        self.amdllvm_cmakelists_copy_path = None

    def _configure_general_build(self):
        super(EB_ROCm_minus_LLVM, self)._configure_general_build()

        cmake_opts = {
            'LLVM_ENABLE_PER_TARGET_RUNTIME_DIR': 'ON',
            'CLANG_DEFAULT_RTLIB': 'compiler-rt',
            'CLANG_DEFAULT_UNWINDLIB': 'libgcc',
            'DEFAULT_ROCM_PATH': self.installdir,
            'LIBOMP_COPY_EXPORTS': 'OFF',
            'CLANG_ENABLE_AMDCLANG': 'ON',
            'LIBOMPTARGET_EXTERNAL_PROJECT_ROCM_DEVICE_LIBS_PATH': os.path.join(
                self.llvm_src_dir, 'amd', 'device-libs'
            ),
        }

        # Only set LLVM_EXTERNAL_PROJECTS if openmp/offload are NOT in runtimes
        # When openmp/offload are present, the runtimes/CMakeLists.txt adds device-libs automatically
        # For older versions without openmp/offload, we need to explicitly add device-libs
        # (before LLVM 22, device-libs always have to be added explicitly)
        no_omp_runtimes = 'openmp' not in self.final_runtimes and 'offload' not in self.final_runtimes
        if LooseVersion(self.version) < LooseVersion('22') or no_omp_runtimes:
            cmake_opts['LLVM_EXTERNAL_PROJECTS'] = '"device-libs"'
            cmake_opts['LLVM_EXTERNAL_DEVICE_LIBS_SOURCE_DIR'] = os.path.join(self.llvm_src_dir, 'amd', 'device-libs')

        if LooseVersion('22') <= LooseVersion(self.version):
            # Set HSA path from rocm-systems source directory
            # Both ROCm 7.2.3+ and ROCm 10.0+ use rocm-systems for ROCR-Runtime
            parent_dir = os.path.join(self.start_dir, '..')
            rocm_systems_matches = glob.glob(os.path.join(parent_dir, 'rocm-systems-*'))
            rocm_systems_path = rocm_systems_matches[0] if rocm_systems_matches else None
            # Pass CMAKE_PREFIX_PATH to the ROCR external project so it can find ClangConfig.cmake
            # Use the build dir so cmake can find it after clang is built but before ROCR configures
            cmake_prefix_path = os.path.join(self.llvm_obj_dir_stage1, 'lib', 'cmake')

            if rocm_systems_path and os.path.exists(rocm_systems_path):
                # Use unified ROCr path from rocm-systems/projects/rocr-runtime
                unified_rocr_path = os.path.join(rocm_systems_path, 'projects', 'rocr-runtime')
                self._cmakeopts.update({
                    'OFFLOAD_EXTERNAL_PROJECT_UNIFIED_ROCR': 'ON',
                    'LIBOMPTARGET_EXTERNAL_PROJECT_HSA_PATH': unified_rocr_path,
                    'OFFLOAD_EXTERNAL_PROJECT_ROCR_CMAKE_ARGS': f'-DCMAKE_PREFIX_PATH={cmake_prefix_path}'
                })
            # Device-libs are always built in stage 1, regardless of bootstrap
            # So always use llvm_obj_dir_stage1 for device-libs path
            amddevicelibs_dir = os.path.join(
                self.llvm_obj_dir_stage1, 'tools', 'device-libs', 'lib', 'cmake', 'AMDDeviceLibs'
            )
            self.runtimes_cmake_args['AMDDeviceLibs_DIR'] = amddevicelibs_dir
            # Also set for the amdgcn-amd-amdhsa per-target runtime
            self._cmakeopts['RUNTIMES_amdgcn-amd-amdhsa_AMDDeviceLibs_DIR'] = amddevicelibs_dir

        # LLVM >= 24 specific configurations (therock-10.2+)
        if LooseVersion('24') <= LooseVersion(self.version):
            # Add sqtt-marker external project
            sqtt_marker_path = os.path.join(self.llvm_src_dir, 'amd', 'sqtt-marker')
            if os.path.exists(sqtt_marker_path):
                self._cmakeopts['LLVM_EXTERNAL_SQTT_MARKER_SOURCE_DIR'] = sqtt_marker_path
                # Append sqtt-marker to LLVM_EXTERNAL_PROJECTS
                if 'LLVM_EXTERNAL_PROJECTS' in cmake_opts:
                    existing = cmake_opts['LLVM_EXTERNAL_PROJECTS'].strip('"')
                    cmake_opts['LLVM_EXTERNAL_PROJECTS'] = f'"{existing};sqtt-marker"'
                else:
                    cmake_opts['LLVM_EXTERNAL_PROJECTS'] = '"sqtt-marker"'

            # Note: SPIRV-LLVM-Translator is auto-detected from llvm/projects/ subdirectory
            # Clear Fortran flags for amdgcn target (flang-24 doesn't support -fno-math-errno)
            if 'flang' in self.final_projects:
                self._cmakeopts['RUNTIMES_amdgcn-amd-amdhsa_CMAKE_Fortran_FLAGS'] = ' '

            # Use AMDGPU.cmake cache files for GPU runtimes
            compiler_rt_cache = os.path.join(self.llvm_src_dir, 'compiler-rt', 'cmake', 'caches', 'AMDGPU.cmake')
            libcxx_cache = os.path.join(self.llvm_src_dir, 'libcxx', 'cmake', 'caches', 'AMDGPU.cmake')
            if os.path.exists(compiler_rt_cache) and os.path.exists(libcxx_cache):
                cache_files = f'{compiler_rt_cache};{libcxx_cache}'
                self._cmakeopts['RUNTIMES_amdgcn-amd-amdhsa_CACHE_FILES'] = f'"{cache_files}"'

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

        intermediate_stage_dir = self.llvm_obj_dir_stage2 if self.cfg['bootstrap'] else self.llvm_obj_dir_stage1
        self.runtimes_cmake_args['AMDDeviceLibs_DIR'] = os.path.join(
            intermediate_stage_dir, 'tools', 'device-libs', 'lib64', 'cmake', 'AMDDeviceLibs'
        )

        # Clear CMAKE_Fortran_FLAGS for flang builds to avoid inheriting unsupported flags like -fno-math-errno
        # Use a single space to ensure the arg is added (empty string would be skipped by _add_cmake_runtime_args)
        if 'flang' in self.final_projects:
            self.runtimes_cmake_args['CMAKE_Fortran_FLAGS'] = ' '

        self._add_cmake_runtime_args()

    def configure_step(self):
        # the openmp component uses the same build dirs, so we need to remove them to make
        # sure that we start with clean ones
        if os.path.exists(os.path.join(self.builddir, 'llvm.obj.1', 'CMakeCache.txt')):
            remove_dir(os.path.join(self.builddir, 'llvm.obj.1'))
            remove_dir(os.path.join(self.builddir, 'llvm.obj.2'))
            remove_dir(os.path.join(self.builddir, 'llvm.obj.3'))

        # Move SPIRV sources into llvm-project tree if present (therock-10.2+)
        # This is done here (before super().configure_step) so it only runs once,
        # even when configure is called multiple times for RPATH wrapper setup
        if LooseVersion('24') <= LooseVersion(self.version):
            spirv_translator_src = os.path.join(self.builddir, 'SPIRV-LLVM-Translator-therock-10.2')
            spirv_translator_dst = os.path.join(self.llvm_src_dir, 'llvm', 'projects', 'spirv-llvm-translator')
            if os.path.exists(spirv_translator_src) and not os.path.exists(spirv_translator_dst):
                move_file(spirv_translator_src, spirv_translator_dst)
                self.log.info("Moved SPIRV-LLVM-Translator to %s", spirv_translator_dst)

            spirv_headers_src = os.path.join(self.builddir, 'SPIRV-Headers-0d25db97cb9b8f725e4c95e4553001710e7fc39d')
            spirv_headers_dst = os.path.join(self.llvm_src_dir, 'spirv-headers')
            if os.path.exists(spirv_headers_src) and not os.path.exists(spirv_headers_dst):
                move_file(spirv_headers_src, spirv_headers_dst)
                self.log.info("Moved SPIRV-Headers to %s", spirv_headers_dst)

        super(EB_ROCm_minus_LLVM, self).configure_step()

        if 'openmp' in self.final_projects:
            # fix path to include dir for omp.h:
            omp_header_regex = [(r'\${CMAKE_BINARY_DIR}/projects/openmp/runtime/src',
                                '${CMAKE_BINARY_DIR}/../../projects/openmp/runtime/src')]
            apply_regex_substitutions(os.path.join(self.llvm_src_dir, 'offload',  'DeviceRTL', 'CMakeLists.txt'),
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
        self._configure_general_build()
