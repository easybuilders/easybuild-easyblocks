##
# Copyright 2026 Ghent University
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
EasyBuild support for building and installing cURL, implemented as an easyblock

@author: Rohit Goswami (SURF)
"""
import os
import re

from easybuild.easyblocks.generic.configuremake import ConfigureMake
from easybuild.framework.easyconfig import CUSTOM
from easybuild.tools.build_log import EasyBuildError, print_warning
from easybuild.tools.config import build_option
from easybuild.tools.modules import get_software_root


class EB_cURL(ConfigureMake):
    """Support for building and installing cURL."""

    @staticmethod
    def extra_options(extra_vars=None):
        """Custom easyconfig parameters for cURL."""
        extra_vars = ConfigureMake.extra_options(extra_vars)
        extra_vars.update({
            'ca_bundle_sysroot': [True, "CA bundle to configure cURL with when EasyBuild is configured to use "
                                        "a sysroot: True uses <sysroot>/etc/ssl/certs/ca-certificates.crt "
                                        "if it exists, an absolute path uses that file, False adds no CA bundle "
                                        "option. Not used without sysroot, or when (pre)configopts already contain "
                                        "--with-ca-bundle, --with-ca-path or their --without-* forms", CUSTOM],
        })
        return extra_vars

    def configure_step(self, *args, **kwargs):
        """Configure cURL, using the CA bundle from the sysroot when EasyBuild is configured to use one."""
        sysroot = build_option('sysroot')
        if sysroot:
            self._add_sysroot_ca_bundle(sysroot)

        # Explicitly disable Brotli if it is not a dependency, to avoid picking up the system library
        # See https://github.com/easybuilders/easybuild-easyconfigs/pull/27543
        if not get_software_root('Brotli'):
            self.cfg.update('configopts', '--without-brotli')

        return super().configure_step(*args, **kwargs)

    def _add_sysroot_ca_bundle(self, sysroot):
        """
        Add --with-ca-bundle to configopts, so cURL uses the CA bundle from the sysroot
        rather than the one configure finds on the build host.
        """
        ca_bundle = self.cfg['ca_bundle_sysroot']

        # don't add --with-ca-bundle to configopts
        if ca_bundle is False:
            self.log.info("ca_bundle_sysroot is False, not adding a CA bundle option for cURL")
            return

        # don't add --with-ca-bundle to configopts, a related option is already present there
        opts = self.cfg['preconfigopts'] + ' ' + self.cfg['configopts']
        if re.search(r'--with(out)?-ca-(bundle|path)\b', opts):
            self.log.info("CA bundle or CA path already specified in (pre)configopts, not overriding it")
            return

        # Resolve ca_bundle to the default location
        if ca_bundle is True:
            ca_bundle = os.path.join(sysroot, 'etc', 'ssl', 'certs', 'ca-certificates.crt')
            if not os.path.isfile(ca_bundle):
                print_warning(f"CA bundle {ca_bundle} not found in sysroot {sysroot}, "
                              "so cURL will use the CA bundle that configure finds on the build host", log=self.log)
                return
        elif not (isinstance(ca_bundle, str) and os.path.isabs(ca_bundle) and os.path.isfile(ca_bundle)):
            raise EasyBuildError("ca_bundle_sysroot must be True, False or an absolute path to an existing file, "
                                 "found: %s", ca_bundle)

        # If we reached this point: actually add the --with-ca-bundle configure option with current value of ca_bundle
        self.log.info("Configuring cURL to use CA bundle %s", ca_bundle)
        self.cfg.update('configopts', f'--with-ca-bundle={ca_bundle}')
