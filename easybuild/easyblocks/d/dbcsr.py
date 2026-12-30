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
EasyBuild support for building and installing DBCSR, implemented as an easyblock
@author: Pavel Tomanek (Inuits/UGent)
"""
from easybuild.easyblocks.generic.cmakemake import CMakeMake
from easybuild.tools.build_log import EasyBuildError
from easybuild.tools.config import build_option
from easybuild.tools.modules import get_software_root


class EB_DBCSR(CMakeMake):
    """Support for building and installing DBCSR."""

    def configure_step(self):
        """Configure DBCSR with optional CUDA support."""

        if get_software_root('CUDA'):
            cuda_cc = build_option('cuda_compute_capabilities') or self.cfg['cuda_compute_capabilities']

            if not cuda_cc:
                raise EasyBuildError(
                    "List of CUDA compute capabilities must be specified, either via "
                    "cuda_compute_capabilities easyconfig parameter or via --cuda-compute-capabilities"
                )

            # DBCSR uses named GPU targets that determine both the CUDA
            # architecture and the embedded kernel tuning parameters.
            gpu_map = {
                '6.0': 'P100',
                '7.0': 'V100',
                '8.0': 'A100',
                # No dedicated sm_86 target is available; sm_80 works on sm_86 (tested on NVIDIA A2).
                '8.6': 'A100',
                '9.0': 'H100',
            }

            gpu_targets = set()

            for cc in cuda_cc:
                if cc not in gpu_map:
                    raise EasyBuildError("Unsupported CUDA compute capability for DBCSR: %s", cc)

                gpu_targets.add(gpu_map[cc])

            # DBCSR supports only one named GPU target per build.
            if len(gpu_targets) != 1:
                raise EasyBuildError(
                    "DBCSR supports only one GPU target per build, requested CUDA compute capabilities: %s",
                    cuda_cc,
                )

            gpu_target = gpu_targets.pop()

            self.log.info("Selected DBCSR GPU target %s for CUDA compute capabilities %s", gpu_target, cuda_cc)

            self.cfg.update('configopts', '-DUSE_ACCEL=cuda -DWITH_GPU=%s' % gpu_target)

        super().configure_step()
