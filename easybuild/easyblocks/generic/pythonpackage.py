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
EasyBuild support for Python packages, implemented as an easyblock

@author: Stijn De Weirdt (Ghent University)
@author: Dries Verdegem (Ghent University)
@author: Kenneth Hoste (Ghent University)
@author: Pieter De Baets (Ghent University)
@author: Jens Timmerman (Ghent University)
@author: Alexander Grund (TU Dresden)
@author: Samuel Moors (Vrije Universiteit Brussel)
@author: Jan Andre Reuter (Forschungszentrum Jülich)
"""
import os
import re
import sys
import tempfile
from easybuild.tools import LooseVersion
from sysconfig import get_config_vars

import easybuild.tools.environment as env
from easybuild.base import fancylogger
from easybuild.easyblocks.python import det_installed_python_packages, det_pip_version, EXTS_FILTER_DUMMY_PACKAGES
from easybuild.easyblocks.python import EXTS_FILTER_PYTHON_PACKAGES, partial_normalize_pip, run_pip_check, run_pip_list
from easybuild.easyblocks.python import set_py_env_vars, UNLIMITED
from easybuild.framework.easyconfig import CUSTOM
from easybuild.framework.easyconfig.default import DEFAULT_CONFIG
from easybuild.framework.easyconfig.templates import PYPI_SOURCE
from easybuild.framework.extensioneasyblock import ExtensionEasyBlock
from easybuild.tools.build_log import EasyBuildError, print_msg, print_warning
from easybuild.tools.config import build_option, PYTHONPATH, EBPYTHONPREFIXES
from easybuild.tools.filetools import change_dir, mkdir, read_file, remove_dir, symlink, which, write_file, search_file
from easybuild.tools.modules import ModEnvVarType, get_software_root
from easybuild.tools.module_generator import ModuleGeneratorLua, ModuleGeneratorTcl
from easybuild.tools.run import run_shell_cmd
from easybuild.tools.utilities import nub
from easybuild.tools.hooks import CONFIGURE_STEP, BUILD_STEP, TEST_STEP, INSTALL_STEP


# Default ulimit for stack size, enforced when ulimit is set to unlimited on the system.
# This is especially important with Python 3.14 and newer, where an unlimited stack size
# can yield an infinite recursion in recursion tests, eventually filling up all available
# memory. See: https://github.com/python/cpython/issues/143460
ULIMIT_DEFAULT = 8192

# not 'easy_install' deliberately, to avoid that pkg installations listed in easy-install.pth get preference
# '.' is required at the end when using easy_install/pip in unpacked source dir
EASY_INSTALL_TARGET = "easy_install"
PIP_INSTALL_CMD = "%(python)s -m pip install --prefix=%(prefix)s %(installopts)s %(loc)s"
SETUP_PY_INSTALL_CMD = "%(python)s setup.py %(install_target)s --prefix=%(prefix)s %(installopts)s"
UNKNOWN = 'UNKNOWN'

# Python installation schemes, see https://docs.python.org/3/library/sysconfig.html#installation-paths;
# posix_prefix is the default upstream installation scheme (and the want to want)
PY_INSTALL_SCHEME_POSIX_PREFIX = 'posix_prefix'
# posix_local is custom installation scheme on Debian/Ubuntu which implies additional action,
# see https://github.com/easybuilders/easybuild-easyblocks/issues/2976
PY_INSTALL_SCHEME_POSIX_LOCAL = 'posix_local'
PY_INSTALL_SCHEMES = [
    PY_INSTALL_SCHEME_POSIX_PREFIX,
    PY_INSTALL_SCHEME_POSIX_LOCAL,
]

CLICK_LUA_AUTOCOMPLETE_TEMPLATE = """
local shell = myShellName()

if (shell == "bash") or (shell == "sh") then
    execute{{cmd="eval \\"$(_{_click_bin_envvar}_COMPLETE=bash_source {_click_bin})\\"", modeA={{"load"}}}}
    execute{{cmd="complete -r {_click_bin} && unset _{_click_bin_nomin}_completion_setup && unset \
_{_click_bin_nomin}_completion", modeA={{"unload"}}}}
elseif (shell == "zsh") then
    execute{{cmd="eval \\"$(_{_click_bin_envvar}_COMPLETE=zsh_source {_click_bin})\\"", modeA={{"load"}}}}
    execute{{cmd="unset '_comps[{_click_bin}]' && unset -f _{_click_bin_nomin}_completion", modeA={{"unload"}}}}
elseif (shell == "fish") then
    execute{{cmd="eval (env _{_click_bin_envvar}_COMPLETE=fish_source {_click_bin})", modeA={{"load"}}}}
    execute{{cmd="complete -e {_click_bin} && functions --erase _{_click_bin_nomin}_completion", modeA={{"unload"}}}}
else
    LmodMessage("Autocompletion cannot be setup automatically for shell: " .. shell)
end
"""

CLICK_TCL_AUTOCOMPLETE_TEMPLATE = """
set shell [module-info shell]
if {{$shell in {{bash fish zsh}}}} {{
    # using "puts stdout" to send command to shell to evaluate requires EnvModules or Lmod >=8.6.18
    if {{![info exists ::env(LMOD_VERSION)] || \\
        [string equal [lindex [lsort -dictionary [list 8.6.18 $::env(LMOD_VERSION)]] 0] 8.6.18] \\
    }} {{
        switch -- [module-info mode] {{
            load {{
                switch -- $shell {{
                    bash {{
                        puts stdout "eval \\"\\$(_{_click_bin_envvar}_COMPLETE=bash_source {_click_bin})\\""
                    }}
                    zsh  {{
                        puts stdout "eval \\"\\$(_{_click_bin_envvar}_COMPLETE=zsh_source {_click_bin})\\""
                    }}
                    fish {{
                        puts stdout "eval (env _{_click_bin_envvar}_COMPLETE=fish_source {_click_bin})"
                    }}
                }}
            }}
            remove - unload {{
                switch -- $shell {{
                    bash {{
                        puts stdout {{unset -f _{_click_bin_nomin}_completion 2>/dev/null || true}}
                        puts stdout {{unset -f _{_click_bin_nomin}_completion_setup 2>/dev/null || true}}
                        puts stdout {{complete -r {_click_bin}}}
                    }}
                    zsh  {{
                        puts stdout {{unset -f _{_click_bin_nomin}_completion 2>/dev/null || true}}
                        puts stdout {{unset '_comps[{_click_bin}]'}}
                    }}
                    fish {{
                        puts stdout {{functions -e _{_click_bin_nomin}_completion}}
                        puts stdout {{complete -e -c {_click_bin}}}
                    }}
                }}
            }}
        }}
    }}
}} else {{
    puts stderr "Autocompletion of `{_click_bin}` cannot be setup automatically for shell: $shell"
}}
"""


def click_lua_autocomplete_script(bin_name):
    """Generate Lua script for setting up autocompletion for Click-based command line tools."""
    bin_name_nomin = bin_name.replace('-', '_')
    click_bin_envvar = bin_name_nomin.upper()
    lua_script = CLICK_LUA_AUTOCOMPLETE_TEMPLATE.format(
        _click_bin=bin_name,
        _click_bin_nomin=bin_name_nomin,
        _click_bin_envvar=click_bin_envvar,
    )
    return lua_script


def click_tcl_autocomplete_script(bin_name):
    """"Generate Tcl script for setting up autocompletion for Click-based command line tools."""
    bin_name_nomin = bin_name.replace('-', '_')
    click_bin_envvar = bin_name_nomin.upper()
    tcl_script = CLICK_TCL_AUTOCOMPLETE_TEMPLATE.format(
        _click_bin=bin_name,
        _click_bin_nomin=bin_name_nomin,
        _click_bin_envvar=click_bin_envvar,
    )
    return tcl_script


def det_python_version(python_cmd):
    """Determine version of specified 'python' command."""
    pycode = 'import sys; print("%s.%s.%s" % sys.version_info[:3])'
    res = run_shell_cmd("%s -c '%s'" % (python_cmd, pycode), hidden=True)
    return res.output.strip()


def pick_python_cmd(req_maj_ver=None, req_min_ver=None, max_py_majver=None, max_py_minver=None):
    """
    Pick 'python' command to use, based on specified version requirements.
    If the major version is specified, it must be an exact match (==).
    If the minor version is specified, it is considered a minimal minor version (>=).

    List of considered 'python' commands (in order)
    * 'python' available through $PATH
    * 'python<major_ver>' available through $PATH
    * 'python<major_ver>.<minor_ver>' available through $PATH
    * Python executable used in current session (sys.executable)
    """
    log = fancylogger.getLogger('pick_python_cmd', fname=False)

    def check_python_cmd(python_cmd):
        """Check whether specified Python command satisfies requirements."""

        # check whether specified Python command is available
        if os.path.isabs(python_cmd):
            if not os.path.isfile(python_cmd):
                log.debug(f"Python command '{python_cmd}' does not exist")
                return False
        else:
            python_cmd_path = which(python_cmd)
            if python_cmd_path is None:
                log.debug(f"Python command '{python_cmd}' not available through $PATH")
                return False

        pyver = LooseVersion(det_python_version(python_cmd))

        if req_maj_ver is not None:
            if req_min_ver is None:
                req_majmin_ver = '%s.0' % req_maj_ver
            else:
                req_majmin_ver = '%s.%s' % (req_maj_ver, req_min_ver)

            # (strict) check for major version
            maj_ver = pyver.version[0]
            if maj_ver != req_maj_ver:
                log.debug(f"Major Python version does not match: {maj_ver} vs {req_maj_ver}")
                return False

            # check for minimal minor version
            if pyver < req_majmin_ver:
                log.debug(f"Minimal requirement for minor Python version not satisfied: {pyver} vs {req_majmin_ver}")
                return False

        if max_py_majver is not None:
            if max_py_minver is None:
                max_ver = int(max_py_majver)
                tested_pyver = pyver.version[0]
            else:
                max_ver = LooseVersion('%s.%s' % (max_py_majver, max_py_minver))
                # Make sure we test only until the minor version, because 3.9.3 > 3.9 but we want to allow this
                tested_pyver = '.'.join(str(v) for v in pyver.version[:2])

            if tested_pyver > max_ver:
                log.debug(f"Python version ({pyver}) on the system is newer than the maximum supported "
                          f"Python version specified in the easyconfig ({max_ver})")
                return False

        # all check passed
        log.debug(f"All check passed for Python command '{python_cmd}'!")
        return True

    # compose list of 'python' commands to consider
    python_cmds = ['python']
    if req_maj_ver:
        python_cmds.append(f'python{req_maj_ver}')
        if req_min_ver:
            python_cmds.append(f'python{req_maj_ver}.{req_min_ver}')
    python_cmds.append(sys.executable)
    log.debug("Considering Python commands: " + ', '.join(python_cmds))

    # try and find a 'python' command that satisfies the requirements
    res = None
    for python_cmd in python_cmds:
        if check_python_cmd(python_cmd):
            log.debug(f"Python command '{python_cmd}' satisfies version requirements!")
            if os.path.isabs(python_cmd):
                res = python_cmd
            else:
                res = which(python_cmd)
            log.debug("Absolute path to retained Python command: " + res)
            break
        else:
            log.debug(f"Python command '{python_cmd}' does not satisfy version requirements "
                      f"(maj: {req_maj_ver}, min: {req_min_ver}), moving on")

    return res


def find_python_cmd(log, req_py_majver, req_py_minver, max_py_majver, max_py_minver, required):
    """Return an appropriate python command to use.

    When python is a dependency use the full path to that.
    Else use req_py_maj/minver (defaulting to the Python being used in this EasyBuild session) to select one.
    If no (matching) python command is found and raise an Error or log a warning depending on the required argument.
    """
    python = None
    python_root = get_software_root('Python')
    # keep in mind that Python may be listed as an allowed system dependency,
    # so just checking Python root is not sufficient
    if python_root:
        bin_python = os.path.join(python_root, 'bin', 'python')
        if os.path.exists(bin_python) and os.path.samefile(which('python'), bin_python):
            # if Python is listed as a (build) dependency, use 'python' command provided that way
            python = bin_python
            log.debug("Retaining 'python' command for Python dependency: " + python)

    if python is None:
        # if no Python version requirements are specified,
        # use major/minor version of Python being used in this EasyBuild session
        if req_py_majver is None:
            if req_py_minver is not None:
                raise EasyBuildError("'req_py_majver' must be specified when 'req_py_minver' is set!")
            req_py_majver = sys.version_info[0]
            req_py_minver = sys.version_info[1]
        # if using system Python, go hunting for a 'python' command that satisfies the requirements
        python = pick_python_cmd(req_maj_ver=req_py_majver, req_min_ver=req_py_minver,
                                 max_py_majver=max_py_majver, max_py_minver=max_py_minver)

    if python:
        log.info("Python command being used: " + python)
    elif required:
        if all(v is None for v in (req_py_majver, req_py_minver, max_py_majver, max_py_minver)):
            error_msg = "Failed to pick Python command to use"
        else:
            error_msg = (f"Failed to pick Python command that satisfies requirements in the easyconfig: "
                         f"req_py_majver = {req_py_majver}, req_py_minver = {req_py_minver}")
            if max_py_majver is not None:
                error_msg += f"max_py_majver = {max_py_majver}, max_py_minver = {max_py_minver}"
        raise EasyBuildError(error_msg)
    else:
        log.warning("No Python command found!")
    return python


def find_python_cmd_from_ec(log, cfg, required):
    """Find a python command using the constraints specified in the EasyConfig"""
    return find_python_cmd(log,
                           cfg['req_py_majver'], cfg['req_py_minver'],
                           max_py_majver=cfg['max_py_majver'],
                           max_py_minver=cfg['max_py_minver'],
                           required=required)


def det_pylibdir(plat_specific=False, python_cmd=None):
    """Determine Python library directory."""
    log = fancylogger.getLogger('det_pylibdir', fname=False)

    if python_cmd is None:
        # use 'python' that is listed first in $PATH if none was specified
        python_cmd = 'python'

    # determine Python lib dir via distutils
    # use run_shell_cmd, we can to talk to the active Python, not the system Python running EasyBuild
    prefix = '/tmp/'
    if LooseVersion(det_python_version(python_cmd)) >= LooseVersion('3.12'):
        # Python 3.12 removed distutils but has a core sysconfig module which is similar
        pathname = 'platlib' if plat_specific else 'purelib'
        vars_param = {'platbase': prefix, 'base': prefix}
        pycode = 'import sysconfig; print(sysconfig.get_path("%s", vars=%s))' % (pathname, vars_param)
    else:
        args = 'plat_specific=%s, prefix="%s"' % (plat_specific, prefix)
        pycode = "import distutils.sysconfig; print(distutils.sysconfig.get_python_lib(%s))" % args
    cmd = "%s -c '%s'" % (python_cmd, pycode.replace("'", '"'))

    log.debug("Determining Python library directory using command '%s'", cmd)

    res = run_shell_cmd(cmd, in_dry_run=True, hidden=True)
    txt = res.output.strip().split('\n')[-1]

    # value obtained should start with specified prefix, otherwise something is very wrong
    if not txt.startswith(prefix):
        raise EasyBuildError("Last line of output of %s does not start with specified prefix %s: %s (exit code %s)",
                             cmd, prefix, res.output, res.exit_code)

    pylibdir = txt[len(prefix):]

    # Ubuntu 24.04: the pylibdir has a leading local/, which causes issues later
    # e.g. when symlinking <installdir>/local/* to <installdir>/*
    # we can safely strip this to get a working installation
    local = 'local/'
    if pylibdir.startswith(local):
        log.info("Removing leading /local from determined pylibdir: %s" % pylibdir)
        pylibdir = pylibdir[len(local):]

    log.debug("Determined pylibdir using '%s': %s", cmd, pylibdir)
    return pylibdir


def get_pylibdirs(python_cmd):
    """Return a list of python library paths to use. The first entry will be the main one"""
    log = fancylogger.getLogger('get_pylibdirs', fname=False)

    # pylibdir is the 'main' Python lib directory
    pylibdir = det_pylibdir(python_cmd=python_cmd)
    log.debug("Python library dir: %s" % pylibdir)

    # on (some) multilib systems, the platform-specific library directory for the system Python is different
    # cfr. http://serverfault.com/a/88739/126446
    # so, we keep a list of different Python lib directories to take into account
    all_pylibdirs = nub([pylibdir, det_pylibdir(plat_specific=True, python_cmd=python_cmd)])
    log.debug("All Python library dirs: %s" % all_pylibdirs)

    # make very sure an entry starting with lib/ is present,
    # since older versions of setuptools hardcode 'lib' rather than using the value produced by
    # distutils.sysconfig.get_python_lib (which may always be lib64/...)
    if not any(pylibdir.startswith('lib' + os.path.sep) for pylibdir in all_pylibdirs):
        pylibdir = os.path.join('lib', *pylibdir.split(os.path.sep)[1:])
        all_pylibdirs.append(pylibdir)
        log.debug("No lib/ entry found in list of Python lib dirs, so added it: %s", all_pylibdirs)
    return all_pylibdirs


def det_py_install_scheme(python_cmd='python'):
    """
    Try to determine active installation scheme used by Python.
    """
    # default installation scheme is 'posix_prefix',
    # see also https://docs.python.org/3/library/sysconfig.html#installation-paths;
    # on Debian/Ubuntu, we may be getting 'posix_local' as custom installation scheme,
    # which injects /local as a subdirectory and cause trouble
    # (see also https://github.com/easybuilders/easybuild-easyblocks/issues/2976)

    log = fancylogger.getLogger('det_py_install_scheme', fname=False)

    # sysconfig._get_default_scheme was renamed to sysconfig.get_default_scheme in Python 3.10
    pyver = det_python_version(python_cmd)
    if LooseVersion(pyver) >= LooseVersion('3.10'):
        get_default_scheme = 'get_default_scheme'
    else:
        get_default_scheme = '_get_default_scheme'

    cmd = "%s -c 'import sysconfig; print(sysconfig.%s())'" % (python_cmd, get_default_scheme)
    log.debug("Determining active Python installation scheme with: %s", cmd)
    res = run_shell_cmd(cmd, hidden=True)
    py_install_scheme = res.output.strip()

    if py_install_scheme in PY_INSTALL_SCHEMES:
        log.info("Active Python installation scheme: %s", py_install_scheme)
    else:
        log.warning("Unknown Python installation scheme: %s", py_install_scheme)

    return py_install_scheme


def handle_local_py_install_scheme(install_dir):
    """
    Handle situation in which 'posix_local' installation scheme was used,
    which implies that <prefix>/local/' rather than <prefix>/ was used as installation prefix...
    """
    # see also https://github.com/easybuilders/easybuild-easyblocks/issues/2976

    log = fancylogger.getLogger('handle_local_py_install_scheme', fname=False)

    install_dir_local = os.path.join(install_dir, 'local')
    if os.path.exists(install_dir_local):
        subdirs = os.listdir(install_dir)
        log.info("Found 'local' subdirectory in installation prefix %s: %s", install_dir, subdirs)

        local_subdirs = os.listdir(install_dir_local)
        log.info("Subdirectories of %s: %s", install_dir_local, local_subdirs)

        # symlink subdirectories of <prefix>/local directly into <prefix>
        cwd = change_dir(install_dir)
        for local_subdir in local_subdirs:
            srcpath = os.path.join('local', local_subdir)
            symlink(srcpath, os.path.join(install_dir, local_subdir), use_abspath_source=False)
        change_dir(cwd)


def symlink_dist_site_packages(install_dir, pylibdirs):
    """
    Symlink site-packages to dist-packages if only the latter is available in the specified directories.
    """
    # in some situations, for example when the default installation scheme is not the upstream default posix_prefix,
    # as is the case in Ubuntu 22.04 (cfr. https://github.com/easybuilders/easybuild-easyblocks/issues/2976),
    # Python packages may get installed in <prefix>/.../dist-packages rather than <prefix>/.../site-packages;
    # we try to determine all possible paths in get_pylibdirs but we still may get it wrong,
    # mostly because distutils.sysconfig.get_python_lib(..., prefix=...) isn't correct when posix_prefix
    # is not the active installation scheme;
    # so taking the coward way out: just symlink site-packages to dist-packages if only latter is available
    dist_pkgs = 'dist-packages'
    for pylibdir in pylibdirs:
        dist_pkgs_path = os.path.join(install_dir, os.path.dirname(pylibdir), dist_pkgs)
        site_pkgs_path = os.path.join(os.path.dirname(dist_pkgs_path), 'site-packages')

        # site-packages may be there as empty directory (see mkdir loop in install_step);
        # just remove it if that's the case so we can symlink to dist-packages
        if os.path.exists(site_pkgs_path) and not os.listdir(site_pkgs_path):
            remove_dir(site_pkgs_path)

        if os.path.exists(dist_pkgs_path) and not os.path.exists(site_pkgs_path):
            symlink(dist_pkgs, site_pkgs_path, use_abspath_source=False)


class PythonPackage(ExtensionEasyBlock):
    """Builds and installs a Python package, and provides a dedicated module file."""

    @staticmethod
    def extra_options(extra_vars=None):
        """Easyconfig parameters specific to Python packages."""
        if extra_vars is None:
            extra_vars = {}
        extra_vars.update({
            'buildcmd': [None, "Command for building the package (e.g. for custom builds resulting in a whl file). "
                               "When using setup.py this will be passed to setup.py and defaults to 'build'. "
                               "Otherwise it will be used as-is. A value of None then skips the build step. "
                               "The template %(python)s will be replace by the currently used Python binary.", CUSTOM],
            'check_ldshared': [None, 'Check Python value of $LDSHARED, correct if needed to "$CC -shared"', CUSTOM],
            'click_autocomplete_bins': [None, "List of command line tools installed by the package that use "
                                              "the 'click' package and for which autocompletion scripts "
                                              "should be generated", CUSTOM],
            'download_dep_fail': [None, "Fail if downloaded dependencies are detected. "
                                  "Defaults to True unless 'use_pip_for_deps' or 'use_pip_requirement' is True.",
                                  CUSTOM],
            'dummy_package': [None, "Install a dummy package empty in contents but visible by Python package managers "
                                    "such as pip", CUSTOM],
            'exts_formatter': [partial_normalize_pip, "Function to format extension names in module file", CUSTOM],
            'fix_python_shebang_for': [['bin/*'], "List of files for which Python shebang should be fixed "
                                                  "to '#!/usr/bin/env python' (glob patterns supported) "
                                                  "(default: ['bin/*'])", CUSTOM],
            'install_src': [None, "Source path to pass to the install command (e.g. a whl file)."
                                  "Defaults to '.' for unpacked sources or the first source file specified", CUSTOM],
            'install_target': ['install', "Option to pass to setup.py", CUSTOM],
            'pip_ignore_installed': [True, "Let pip ignore installed Python packages (i.e. don't remove them)", CUSTOM],
            'pip_no_build_isolation': [True, "Use --no-build-isolation with pip install", CUSTOM],
            'pip_no_index': [None, "Pass --no-index to pip to disable connecting to PyPi entirely which also disables "
                                   "the pip version check. Enabled by default when pip_ignore_installed=True", CUSTOM],
            'pip_verbose': [None, "Pass --verbose to 'pip install' (if pip is used). "
                                  "Enabled by default if the EB option --debug is used.", CUSTOM],
            'req_py_majver': [None, "Required major Python version (only relevant when using system Python)", CUSTOM],
            'req_py_minver': [None, "Required minor Python version (only relevant when using system Python)", CUSTOM],
            'max_py_majver': [None, "Maximum major Python version (only relevant when using system Python)", CUSTOM],
            'max_py_minver': [None, "Maximum minor Python version (only relevant when using system Python)", CUSTOM],
            'sanity_pip_check': [True, "Run 'python -m pip check' to ensure all required Python packages are "
                                       "installed and check for any package with an invalid (0.0.0) version.", CUSTOM],
            'sanity_check_pip_list': [None, "Check if specified package names and versions match 'python -m pip list' "
                                            "output as part of 'sanity_pip_check'. Enabled by default. Raises an "
                                            "error on failure if explicitly set to True or if '--upload-test-report' "
                                            "is set; otherwise, emits a warning.", CUSTOM],
            'runtest': [True, "Run unit tests.", CUSTOM],  # overrides default
            'testinstall': [False, "Install into temporary directory prior to running the tests.", CUSTOM],
            'ulimit': [None, f"Set ulimit -s to specified value. Default: Limit to {ULIMIT_DEFAULT} if unlimited.",
                       CUSTOM],
            'unpack_sources': [None, "Unpack sources prior to build/install. Defaults to 'True' except for whl files",
                               CUSTOM],
            # A version of 0.0.0 is usually an error on installation unless the package does really not provide a
            # version. Those would fail the (extended) sanity_pip_check. So as a last resort they can be added here
            # and will be excluded from that check. Note that the display name is required, i.e. from `pip list`.
            'unversioned_packages': [[], "List of packages that don't have a version at all, i.e. show 0.0.0", CUSTOM],
            'use_pip': [True, "Install using '%s'" % PIP_INSTALL_CMD, CUSTOM],
            'use_pip_editable': [False, "Install using 'pip install --editable'", CUSTOM],
            # see https://packaging.python.org/tutorials/installing-packages/#installing-setuptools-extras
            'use_pip_extras': [None, "String with comma-separated list of 'extras' to install via pip", CUSTOM],
            'use_pip_for_deps': [False, "Install dependencies using '%s'" % PIP_INSTALL_CMD, CUSTOM],
            'use_pip_requirement': [False, "Install using 'python -m pip install --requirement'. The sources is "
                                           "expected to be the requirements file.", CUSTOM],
            'zipped_egg': [False, "Install as a zipped eggs", CUSTOM],
        })
        # Use PYPI_SOURCE as the default for source_urls.
        # As PyPi ignores the casing in the path part of the URL (but not the filename) we can always use PYPI_SOURCE.
        if 'source_urls' not in extra_vars:
            # Create a copy so the defaults are not modified by the following line
            src_urls = DEFAULT_CONFIG['source_urls'][:]
            src_urls[0] = [PYPI_SOURCE]
            extra_vars['source_urls'] = src_urls

        return ExtensionEasyBlock.extra_options(extra_vars=extra_vars)

    def __init__(self, *args, **kwargs):
        """Initialize custom class variables."""
        super().__init__(*args, **kwargs)

        self.sitecfg = None
        self.sitecfgfn = 'site.cfg'
        self.sitecfglibdir = None
        self.sitecfgincdir = None
        self.testinstall = self.cfg['testinstall']
        self.pypkg_test_installdir = None
        self.testcmd = None
        self.unpack_options = self.cfg['unpack_options']

        self.require_python = True
        self.python_cmd = None
        self.pylibdir = UNKNOWN
        self.all_pylibdirs = [UNKNOWN]

        self.click_autocomplete_bins = self.cfg.get('click_autocomplete_bins') or []

        self.install_cmd_output = ''

        # make sure there's no site.cfg in $HOME, because setup.py will find it and use it
        home = os.path.expanduser('~')
        if os.path.exists(os.path.join(home, 'site.cfg')):
            raise EasyBuildError("Found site.cfg in your home directory (%s), please remove it.", home)

        # dummy packages have no sources
        if self.cfg.get('dummy_package', False):
            self.log.info(f"Disabling sources for dummy package {self.name}-{self.version}")
            self.cfg['source_urls'] = []
            self.cfg['sources'] = []

        # use lowercase name as default value for expected module name (used in sanity check)
        if 'modulename' not in self.options:
            self.options['modulename'] = self.name.lower().replace('-', '_')
            self.log.info("Using default value for expected module name (lowercase software name): '%s'",
                          self.options['modulename'])

        # Set default if 'download_dep_fail' was left unspecified
        if self.cfg.get('download_dep_fail') is None:
            if self.cfg.get('use_pip_for_deps') or self.cfg.get('use_pip_requirement'):
                self.cfg['download_dep_fail'] = False  # Those 2 options will always download dependencies
            elif self.is_extension:
                # only for Python packages installed as extensions:
                # inherit setting for detection of downloaded dependencies from parent,
                self.cfg['download_dep_fail'] = self.master.cfg['exts_download_dep_fail']
                self.log.info("Inherited setting for detection of downloaded dependencies from parent: %s",
                              self.cfg['download_dep_fail'])
            else:
                self.cfg['download_dep_fail'] = True

        # figure out whether this Python package is being installed for multiple Python versions
        self.multi_python = 'Python' in self.cfg['multi_deps']

        self.determine_install_command()

        set_py_env_vars(self.log)

        # avoid that lib subdirs are appended to $*LIBRARY_PATH if they don't provide libraries
        # typically, only lib/pythonX.Y/site-packages should be added to $PYTHONPATH (see make_module_extra)
        try:
            self.module_load_environment.LD_LIBRARY_PATH.type = ModEnvVarType.PATH_WITH_TOP_FILES
            self.module_load_environment.LIBRARY_PATH.type = ModEnvVarType.PATH_WITH_TOP_FILES
        except KeyError as e:
            if self.is_extension:
                # When used as a conda extension the 2 variables are fully removed, so no need to change their type
                self.log.debug(f'Ignoring error when setting type of (LD_)LIBRARY_PATH module variables: {e}')
            else:
                raise

    def set_ulimit(self):
        """
        Sets the ulimit stack size based on the ulimit config option.
        Stack size is never set to any value above the hard limit specified by the system.
        If the user has not set any stack size and the system specifies unlimited, set the
        value to the default of ULIMIT_DEFAULT.
        If the system specified anything else than unlimited, we only update the stack size
        if it was set by the user.
        """
        # determine current stack size limit
        res = run_shell_cmd("ulimit -s", hidden=True)
        curr_ulimit_s = res.output.strip()
        if not self.cfg['ulimit']:
            if curr_ulimit_s != UNLIMITED:
                return
            self.cfg['ulimit'] = ULIMIT_DEFAULT

        # figure out hard limit for stack size limit;
        # this determines whether or not we can use "ulimit -s self.cfg['ulimit']"
        res = run_shell_cmd("ulimit -s -H", hidden=True)
        max_ulimit_s = res.output.strip()

        if max_ulimit_s != UNLIMITED and int(self.cfg['ulimit']) < int(max_ulimit_s):
            msg = "Current stack size limit is %s, and can not be set to %s due to hard limit of %s;"
            msg += " setting stack size limit to %s instead, "
            msg += " this may break part of the compilation..."
            print_warning(msg % (curr_ulimit_s, self.cfg['ulimit'], max_ulimit_s, max_ulimit_s))
            self.cfg['ulimit'] = max_ulimit_s

        self.log.info(f"Current stack size limit is {curr_ulimit_s}, limiting stack size to {self.cfg['ulimit']}")
        for opt in 'prebuildopts', 'pretestopts', 'preconfigopts':
            self.cfg.update(opt, "ulimit -s %s && " % self.cfg['ulimit'])

    def determine_install_command(self):
        """
        Determine install command to use.
        """
        self.py_installopts = []
        if self.cfg.get('use_pip', True) or self.cfg.get('use_pip_editable', False):
            self.use_setup_py = False
            self.install_cmd = PIP_INSTALL_CMD

            pip_verbose = self.cfg.get('pip_verbose')
            if pip_verbose or (pip_verbose is None and build_option('debug')):
                self.py_installopts.append('--verbose')

            # don't auto-install dependencies with pip unless use_pip_for_deps=True
            # the default is use_pip_for_deps=False
            if self.cfg.get('use_pip_for_deps'):
                self.log.info("Using pip to also install the dependencies")
            else:
                self.log.info("Using pip with --no-deps option")
                self.py_installopts.append('--no-deps')

            if self.cfg.get('pip_ignore_installed', True):
                # don't (try to) uninstall already availale versions of the package being installed
                self.py_installopts.append('--ignore-installed')

            if self.cfg.get('zipped_egg', False):
                self.py_installopts.append('--egg')

            pip_no_index = self.cfg.get('pip_no_index')
            if pip_no_index or (pip_no_index is None and self.cfg.get('download_dep_fail', True)):
                self.py_installopts.append('--no-index')

        else:
            self.use_setup_py = True
            self.install_cmd = SETUP_PY_INSTALL_CMD

            install_target = self.cfg.get_ref('install_target')
            if install_target == EASY_INSTALL_TARGET:
                self.install_cmd += " %(loc)s"
                self.py_installopts.append('--no-deps')
            if self.cfg.get('zipped_egg', False):
                if install_target == EASY_INSTALL_TARGET:
                    self.py_installopts.append('--zip-ok')
                else:
                    raise EasyBuildError("Installing zipped eggs requires using easy_install or pip")

        self.log.info("Using '%s' as install command", self.install_cmd)

    def set_pylibdirs(self):
        """Set Python lib directory-related class variables."""

        self.all_pylibdirs = get_pylibdirs(python_cmd=self.python_cmd)
        self.pylibdir = self.all_pylibdirs[0]

    def verify_eb_pythonprefixes(self):
        """Warn if mixing dependency modules with $PYTHONPATH and $EBPYTHONPREFIXES"""
        python_root = get_software_root('Python')
        # Our site-customize is installed into the Python module. If that isn't loaded there is nothing to check.
        if not python_root:
            return
        pythonpaths_var = os.environ.get('PYTHONPATH')
        if not (os.environ.get(EBPYTHONPREFIXES) and pythonpaths_var):
            self.log.debug('At most one of $PYTHONPATH and $%s is set. Skipping conflict check.', EBPYTHONPREFIXES)
            return
        # Check if any entry from $PYTHONPATH is from a dependent module.
        # Resolve symlinks (only works for existing paths) to match the strings later.
        pythonpaths = [os.path.realpath(path) for path in pythonpaths_var.split(os.path.pathsep)
                       if os.path.exists(path)]
        # Check only paths that could be replaced by $EBPYTHONPREFIXES to avoid false positives
        pythonpaths = [path for path in pythonpaths if path.endswith(os.sep + self.pylibdir)]
        self.log.debug('Keeping %s from $PYTHONPATH=%s for checking', pythonpaths, pythonpaths_var)

        def is_in_pythonpaths(dependency):
            if dependency['name'] == 'Python':
                return False  # Ignore the Python module
            try:
                root = os.path.realpath(get_software_root(dependency['name']))
            except OSError:
                return False
            # Search for the path or a subdirectory of it
            return any(path == root or path.startswith(root + os.sep) for path in pythonpaths)

        conflicts = [dep['name'] for dep in self.cfg.dependencies() if is_in_pythonpaths(dep)]
        if conflicts:
            print_warning('The following modules set $PYTHONPATH but $%s is also used: %s\n'
                          'Mixing such modules might cause unexpected results during the build of Python packages. '
                          'Try rebuilding the module files to use either $PYTHONPATH or $%s.',
                          EBPYTHONPREFIXES, ', '.join(conflicts), EBPYTHONPREFIXES)

    def prepare_python(self):
        """Python-specific preparations."""

        self.python_cmd = find_python_cmd_from_ec(self.log, self.cfg, self.require_python)

        if self.python_cmd:
            self.set_pylibdirs()
            self.verify_eb_pythonprefixes()

        self.set_ulimit()

    def _should_unpack_source(self):
        """Determine whether we need to unpack the source(s)"""

        unpack_sources = self.cfg.get('unpack_sources')

        # if unpack_sources is not specified, check file extension of (first) source file
        if unpack_sources is None:
            src = self.src
            # we may have a list of sources, only consider first source file in that case
            if isinstance(src, (list, tuple)):
                if src:
                    src = src[0]
                    # source file specs (incl. path) could be specified via a dict
                    if isinstance(src, dict) and 'path' in src:
                        src = src['path']
                else:
                    unpack_sources = False

            # if undecided, check the source file extension: don't try to unpack wheels (*.whl)
            if unpack_sources is None:
                _, ext = os.path.splitext(src)
                unpack_sources = ext.lower() != '.whl'

        return unpack_sources

    def get_installed_python_packages(self, names_only=True, python_cmd=None):
        """Return list of Python packages that are installed

        When names_only is True then only the names are returned, else the full info from `pip list`.
        Note that the names are reported by pip and might be different to the name that need to be used to import it
        """
        if python_cmd is None:
            python_cmd = self.python_cmd
        return det_installed_python_packages(names_only=names_only, python_cmd=python_cmd)

    def using_pip_install(self):
        """
        Check whether 'pip install --prefix' is being used to install Python packages.
        """
        if self.install_cmd.startswith(PIP_INSTALL_CMD):
            self.log.debug("Using 'pip install' for installing Python packages: %s" % self.install_cmd)
            return True
        else:
            self.log.debug("Not using 'pip install' for installing Python packages (install command template: %s)",
                           self.install_cmd)
            return False

    def using_local_py_install_scheme(self):
        """
        Determine whether the custom 'posix_local' Python installation scheme is actually used.
        This requires that 'pip install --prefix' is used, since the active Python installation scheme
        doesn't matter when using 'python setup.py install --prefix'.
        """
        if not self.using_pip_install():
            return False
        # see also  https://github.com/easybuilders/easybuild-easyblocks/issues/2976
        return det_py_install_scheme(python_cmd=self.python_cmd) == PY_INSTALL_SCHEME_POSIX_LOCAL

    def should_use_ebpythonprefixes(self) -> bool:
        """
        Determine if we should update $EBPYTHONPREFIXES rather than $PYTHONPATH.
        If this Python package was installed for multiple Python versions, the package is using
        .pth files, or if we prefer it; note: although EasyBuild framework also has logic for
        this in EasyBlock.make_module_extra, we retain full control here, since the logic is
        slightly different.
        """

        use_ebpythonprefixes = False
        runtime_deps = self.cfg.dependency_names(runtime_only=True)

        if 'Python' in runtime_deps:
            self.log.info("Found Python runtime dependency, so considering $EBPYTHONPREFIXES...")
            if build_option('prefer_python_search_path') == EBPYTHONPREFIXES:
                self.log.info("Preferred Python search path is $EBPYTHONPREFIXES, so using that")
                use_ebpythonprefixes = True

        # Check if the installdir or sources contain any .pth files. For them to work correctly,
        # Python needs these files to be in the sitedir path. While this typically works system-wide
        # or in a venv, having Python modules in separate directories is unusual, and only having
        # $PYTHONPATH will ignore these files.
        # Our sitecustomize.py adds paths in $EBPYTHONPREFIXES to the sitedir path though, allowing
        # these .pth files to work as expected. See: https://docs.python.org/3/library/site.html#module-site
        # .pth files always should be in the site folder, so most of the path is fixed.
        # Try the installation directory first
        _, install_path_configuration_files = search_file([self.installdir], r".*\.pth$", silent=True)
        if self.installdir and install_path_configuration_files:
            self.log.info(f"Found path configuration file in installation directory '{self.installdir}'. "
                          "Enabling $EBPYTHONPREFIXES...")
            use_ebpythonprefixes = True
        # If we did a test installation, check that one as well. Ensure that pypkg_test_installdir is set,
        # since that might not be the case for sanity_check_only or module_only.
        if self.testinstall and self.pypkg_test_installdir:
            _, test_path_configuration_files = search_file([self.pypkg_test_installdir], r".*\.pth$", silent=True)
            if test_path_configuration_files:
                self.log.info("Found path configuration file in test installation directory "
                              f"'{self.pypkg_test_installdir}'. Enabling $EBPYTHONPREFIXES...")
                use_ebpythonprefixes = True

        return self.multi_python or use_ebpythonprefixes

    def compose_install_command(self, prefix, extrapath=None, installopts=None, install_src=None):
        """Compose full install command."""

        if self.using_pip_install():

            pip_version = det_pip_version(python_cmd=self.python_cmd)
            if pip_version:
                # pip 8.x or newer required, because of --prefix option being used
                if LooseVersion(pip_version) >= LooseVersion('8.0'):
                    self.log.info("Found pip version %s, OK", pip_version)
                else:
                    raise EasyBuildError("Need pip version 8.0 or newer, found version %s", pip_version)

                # pip 10.x introduced a nice new "build isolation" feature (enabled by default),
                # which will download and install in a list of build dependencies specified in a pyproject.toml file
                # (see also https://pip.pypa.io/en/stable/reference/pip/#pep-517-and-518-support);
                # since we provide all required dependencies already, we disable this via --no-build-isolation
                if LooseVersion(pip_version) >= LooseVersion('10.0'):
                    pip_no_build_isolation = self.cfg.get('pip_no_build_isolation', True)
                    no_build_isolation_flag = '--no-build-isolation'
                    if pip_no_build_isolation and no_build_isolation_flag not in self.cfg['installopts']:
                        self.py_installopts.append(no_build_isolation_flag)

            elif not self.dry_run:
                raise EasyBuildError("Failed to determine pip version!")

        cmd = []
        if extrapath:
            cmd.append(extrapath)

        loc = self.cfg.get('install_src') if install_src is None else install_src

        if not loc:
            if self._should_unpack_source() or not self.src:
                # specify current directory
                loc = '.'
            elif isinstance(self.src, str):
                # for extensions, self.src specifies the location of the source file
                loc = self.src
            else:
                # otherwise, self.src is a list of dicts, one element per source file
                loc = self.src[0]['path']

        if self.using_pip_install():
            extras = self.cfg.get('use_pip_extras')
            if extras:
                loc += '[%s]' % extras

        if installopts is None:
            installopts = ' '.join([self.cfg['installopts']] + self.py_installopts)

        if self.cfg.get('use_pip_editable', False):
            # add --editable option when requested, in the right place (i.e. right before the location specification)
            loc = "--editable %s" % loc

        if self.cfg.get('use_pip_requirement', False):
            # add --requirement option when requested, in the right place (i.e. right before the location specification)
            loc = "--requirement %s" % loc

        cmd.extend([
            self.cfg['preinstallopts'],
            self.install_cmd % {
                'installopts': installopts,
                'install_target': self.cfg['install_target'],
                'loc': loc,
                'prefix': prefix,
                'python': self.python_cmd,
            },
        ])

        return ' '.join(cmd)

    def install_dummy_package(self):
        """
        Create dist-info directory inside site-packages with the metadata for
        the given target package
        """
        py_package_metadata = [
            "Metadata-Version: 2.1",
            f"Name: {self.name}",
            f"Version: {self.version}",
        ]

        # make dist-info directory
        dist_info_name = self.name.replace('-', '_') + f"-{self.version}.dist-info"
        dist_info_path = os.path.join(self.installdir, self.pylibdir, dist_info_name)
        mkdir(dist_info_path, parents=True)

        # install METADATA file
        metadata_path = os.path.join(dist_info_path, 'METADATA')
        write_file(metadata_path, '\n'.join(py_package_metadata))

        self.log.info(f"Installation of dummy package for {self.name}-{self.version} successfull: {metadata_path}")

    def py_post_install_shenanigans(self, install_dir):
        """
        Run post-installation shenanigans on specified installation directory, incl:
        * dealing with 'local' subdirectory in install directory in case 'posix_local' installation scheme was used;
        * symlinking site-packages to dist-packages if only the former is available;
        """
        if self.using_local_py_install_scheme():
            self.log.debug("Looks like the active Python installation scheme injected a 'local' subdirectory...")
            handle_local_py_install_scheme(install_dir)
        else:
            self.log.debug("Looks like active Python installation scheme did not inject a 'local' subdirectory, good!")

        py_install_scheme = det_py_install_scheme(python_cmd=self.python_cmd)
        if py_install_scheme != PY_INSTALL_SCHEME_POSIX_PREFIX:
            symlink_dist_site_packages(install_dir, self.all_pylibdirs)

    def extract_step(self):
        """Unpack source files, unless instructed otherwise."""
        if self._should_unpack_source():
            super().extract_step()

    def pre_install_extension(self):
        """Prepare for installing Python package."""
        super().pre_install_extension()
        self.prepare_python()

    def prepare_step(self, *args, **kwargs):
        """Prepare for building and installing this Python package."""
        super().prepare_step(*args, **kwargs)
        self.prepare_python()

    def configure_step(self):
        """Configure Python package build/install."""

        set_py_env_vars(self.log)

        if self.python_cmd is None:
            self.prepare_python()

        if self.sitecfg is not None:
            # used by some extensions, like numpy, to find certain libs

            finaltxt = self.sitecfg
            if self.sitecfglibdir:
                repl = self.sitecfglibdir
                finaltxt = finaltxt.replace('SITECFGLIBDIR', repl)

            if self.sitecfgincdir:
                repl = self.sitecfgincdir
                finaltxt = finaltxt.replace('SITECFGINCDIR', repl)

            self.log.debug("Using %s: %s" % (self.sitecfgfn, finaltxt))
            if os.path.exists(self.sitecfgfn):
                txt = read_file(self.sitecfgfn)
                self.log.debug("Found %s: %s" % (self.sitecfgfn, txt))
            write_file(self.sitecfgfn, finaltxt)

        # conservatively auto-enable checking of $LDSHARED if it is not explicitely enabled or disabled
        # only do this for sufficiently recent Python versions (>= 3.7 or Python 2.x >= 2.7.15)
        if self.cfg.get('check_ldshared') is None:
            pyver = det_python_version(self.python_cmd)
            recent_py2 = pyver.startswith('2') and LooseVersion(pyver) >= LooseVersion('2.7.15')
            if recent_py2 or LooseVersion(pyver) >= LooseVersion('3.7'):
                self.log.info("Checking of $LDSHARED auto-enabled for sufficiently recent Python version %s", pyver)
                self.cfg['check_ldshared'] = True
            else:
                self.log.info("Not auto-enabling checking of $LDSHARED, Python version %s is not recent enough", pyver)

        # ensure that LDSHARED uses CC
        if self.cfg.get('check_ldshared', False):
            curr_cc = os.getenv('CC')
            python_ldshared = get_config_vars('LDSHARED')[0]
            if python_ldshared and curr_cc:
                if python_ldshared.split(' ')[0] == curr_cc:
                    self.log.info("Python's value for $LDSHARED ('%s') uses current $CC value ('%s'), not touching it",
                                  python_ldshared, curr_cc)
                else:
                    self.log.info("Python's value for $LDSHARED ('%s') doesn't use current $CC value ('%s'), fixing",
                                  python_ldshared, curr_cc)
                    env.setvar("LDSHARED", curr_cc + " -shared")
            else:
                if curr_cc:
                    self.log.info("No $LDSHARED found for Python, setting to '%s -shared'", curr_cc)
                    env.setvar("LDSHARED", curr_cc + " -shared")
                else:
                    self.log.info("No value set for $CC, so not touching $LDSHARED either")

        # gives CMake a hint for which Python version to use, if a Python dependency is used
        python_root = get_software_root('Python')
        if python_root:
            env.setvar('Python3_ROOT_DIR', python_root)

        # creates log entries for python being used, for debugging
        cmd = "%(python)s -V; %(python)s -c 'import sys; print(sys.executable, sys.path)'"
        run_shell_cmd(cmd % {'python': self.python_cmd}, hidden=True)

    def build_step(self):
        """Build Python package using setup.py"""

        if self.cfg.get('dummy_package', False):
            self.log.info(f"Skipping build step for installation of dummy package {self.name}-{self.version}")
            return

        # inject extra '%(python)s' template value before getting value of 'buildcmd' custom easyconfig parameter
        self.cfg.template_values['python'] = self.python_cmd
        build_cmd = self.cfg['buildcmd']

        if self.use_setup_py:

            if get_software_root('CMake'):
                include_paths = os.pathsep.join(self.toolchain.get_variable("CPPFLAGS", list))
                library_paths = os.pathsep.join(self.toolchain.get_variable("LDFLAGS", list))
                env.setvar("CMAKE_INCLUDE_PATH", include_paths)
                env.setvar("CMAKE_LIBRARY_PATH", library_paths)

            if not build_cmd:
                build_cmd = 'build'  # Default value for setup.py
            build_cmd = f"{self.python_cmd} setup.py {build_cmd}"

        if build_cmd:
            cmd = ' '.join([self.cfg['prebuildopts'], build_cmd, self.cfg['buildopts']])
            res = run_shell_cmd(cmd)

            # keep track of all output, so we can check for auto-downloaded dependencies;
            # take into account that build/install steps may be run multiple times
            # We consider the build and install output together as downloads likely happen here if this is run
            self.install_cmd_output += res.output

    def test_step(self, return_output_ec=False):
        """
        Test the built Python package.

        :param return_output: return output and exit code of test command
        """

        if self.cfg.get('dummy_package', False):
            self.log.info(f"Skipping test step for installation of dummy package {self.name}-{self.version}")
            return None

        # By default, xdist's `-n auto` setting autodetects the amount of physical cores, causing issues on partial
        # node allocations.
        # This instead restricts it to the level of parallelism set by EasyBuild
        # See also https://github.com/easybuilders/easybuild/issues/941
        env.setvar('PYTEST_XDIST_AUTO_NUM_WORKERS', str(self.cfg.parallel))

        if isinstance(self.cfg['runtest'], str):
            self.testcmd = self.cfg['runtest']

        if self.cfg['runtest'] and self.testcmd is not None:
            extrapath = ""

            out, ec = (None, None)

            if self.testinstall:
                # install in test directory and export PYTHONPATH and / or EBPYTHONPREFIX if we need it

                try:
                    if self.pypkg_test_installdir is None:
                        self.pypkg_test_installdir = tempfile.mkdtemp()

                    # if posix_local is the active installation scheme there will be
                    # a 'local' subdirectory in the specified prefix;
                    if self.using_local_py_install_scheme():
                        actual_installdir = os.path.join(self.pypkg_test_installdir, 'local')
                    else:
                        actual_installdir = self.pypkg_test_installdir
                    # Export the temporary installdir as an environment variable
                    # Some tests (e.g. for astropy) require to be run in the installdir
                    env.setvar('EB_PYTHONPACKAGE_TEST_INSTALLDIR', actual_installdir)

                    self.log.debug("Pre-creating subdirectories in %s: %s", actual_installdir, self.all_pylibdirs)
                    for pylibdir in self.all_pylibdirs:
                        mkdir(os.path.join(actual_installdir, pylibdir), parents=True)
                except OSError as err:
                    raise EasyBuildError("Failed to create test install dir: %s", err)

                # print Python search path (just debugging purposes)
                run_shell_cmd("%s -c 'import sys; print(sys.path)'" % self.python_cmd, hidden=True)

                # add install location to both $PYTHONPATH and $PATH
                abs_pylibdirs = [os.path.join(actual_installdir, pylibdir) for pylibdir in self.all_pylibdirs]
                extrapath = "export PYTHONPATH=%s && " % os.pathsep.join(abs_pylibdirs + ['$PYTHONPATH'])
                extrapath += "export PATH=%s:$PATH && " % os.path.join(actual_installdir, 'bin')

                cmd = self.compose_install_command(self.pypkg_test_installdir, extrapath=extrapath)
                run_shell_cmd(cmd)

                self.py_post_install_shenanigans(self.pypkg_test_installdir)

                # Requires having the installation in place to work correctly, since no path configuration files
                # will be found otherwise
                if self.should_use_ebpythonprefixes():
                    extrapath += "export EBPYTHONPREFIXES=%s && " % os.pathsep.join([self.pypkg_test_installdir]
                                                                                    + ['$EBPYTHONPREFIXES'])
            if self.testcmd:
                testcmd = self.testcmd % {'python': self.python_cmd}
                cmd = ' '.join([
                    extrapath,
                    self.cfg['pretestopts'],
                    testcmd,
                    self.cfg['testopts'],
                ])

                if return_output_ec:
                    res = run_shell_cmd(cmd, fail_on_error=False)
                    # need to retrieve ec by not failing on error
                    (out, ec) = (res.output, res.exit_code)
                else:
                    run_shell_cmd(cmd)

            if return_output_ec:
                return (out, ec)

        return None

    def install_step(self):
        """Install Python package to a custom path using setup.py"""

        if self.cfg.get('dummy_package', False):
            self.install_dummy_package()
            return

        # if posix_local is the active installation scheme there will be
        # a 'local' subdirectory in the specified prefix;
        # see also https://github.com/easybuilders/easybuild-easyblocks/issues/2976
        if self.using_local_py_install_scheme():
            actual_installdir = os.path.join(self.installdir, 'local')
        else:
            actual_installdir = self.installdir

        # create expected directories
        abs_pylibdirs = [os.path.join(actual_installdir, pylibdir) for pylibdir in self.all_pylibdirs]
        self.log.debug("Pre-creating subdirectories %s in %s...", abs_pylibdirs, actual_installdir)
        for pylibdir in abs_pylibdirs:
            mkdir(pylibdir, parents=True)

        abs_bindir = os.path.join(actual_installdir, 'bin')

        # set PYTHONPATH and PATH as expected

        # When using the system Python also include /usr/local as on some systems (e.g. EL 10 with Python 3.12)
        # the site config at /usr/lib64/python3.12/site.py only adds the /usr/local folder when NOT using
        # $PYTHONNOUSERSITE, which we set explicitely.
        # This then causes packages installed by admins with `pip` to not be found,
        # see also https://github.com/easybuilders/easybuild-easyblocks/issues/4100
        if self.toolchain.is_system_toolchain():
            sys_libdir = os.path.join('/usr/local', self.pylibdir)
            sysroot = build_option('sysroot')
            if sysroot:
                sys_libdir = os.path.join(sysroot, sys_libdir)
            abs_pylibdirs.append(sys_libdir)

        old_values = {}
        for name, new_values in (('PYTHONPATH', abs_pylibdirs), ('PATH', [abs_bindir])):
            old_value = os.getenv(name)
            old_values[name] = old_value
            new_value = os.pathsep.join(new_values + ([old_value] if old_value else []))
            env.setvar(name, new_value, verbose=False)

        # actually install Python package
        cmd = self.compose_install_command(self.installdir)
        res = run_shell_cmd(cmd)

        # keep track of all output from install command, so we can check for auto-downloaded dependencies;
        # take into account that install step may be run multiple times
        # (for iterated installations over multiply Python versions)
        self.install_cmd_output += res.output

        self.py_post_install_shenanigans(self.installdir)

        # fix shebangs if specified
        self.fix_shebang()

        # restore env vars if it they were set
        for name in ('PYTHONPATH', 'PATH'):
            value = old_values[name]
            if value is not None:
                env.setvar(name, value, verbose=False)

    def install_extension(self, *args, **kwargs):
        """Perform the actual Python package build/installation procedure"""

        if self.cfg.get('dummy_package', False):
            self.install_dummy_package()
            return

        # we unpack unless explicitly told otherwise
        kwargs.setdefault('unpack_src', self._should_unpack_source())
        super().install_extension(*args, **kwargs)

        # configure, build, test, install
        # See EasyBlock.get_steps
        steps = [
            (CONFIGURE_STEP, 'configuring', [lambda x: x.configure_step], True),
            (BUILD_STEP, 'building', [lambda x: x.build_step], True),
            (TEST_STEP, 'testing', [lambda x: x._test_step], True),
            (INSTALL_STEP, "installing", [lambda x: x.install_step], True),
        ]
        self.skip = False  # --skip does not apply here
        self.silent = build_option('silent')
        # See EasyBlock.run_all_steps
        for (step_name, descr, step_methods, skippable) in steps:
            if self.skip_step(step_name, skippable):
                print_msg("\t%s [skipped]" % descr, log=self.log, silent=self.silent)
            else:
                if self.dry_run:
                    self.dry_run_msg("\t%s... [DRY RUN]\n", descr)
                else:
                    print_msg("\t%s..." % descr, log=self.log, silent=self.silent)
                    for step_method in step_methods:
                        step_method(self)()

    def load_module(self, *args, **kwargs):
        """(Re)set environment variables after loading module file for this software.

        Required here to ensure the variables are also defined for stand-alone installations,
        because the environment is reset to the initial environment right before loading the module.
        """

        super().load_module(*args, **kwargs)
        set_py_env_vars(self.log)

    def sanity_check_load_module(self, *args, **kwargs):
        """
        Load module to prepare environment for sanity check.
        Also make sure that Python command to use has been figured out.
        """
        mod_data = super().sanity_check_load_module(*args, **kwargs)

        if self.python_cmd is None:
            self.prepare_python()

        return mod_data

    @property
    def package_name(self):
        """Determine the intended Python package name

        Uses `extension_name` if set falling back to `name`
        """
        pkg_name = self.cfg['extension_name']
        return self.name if pkg_name is None else pkg_name

    def sanity_check_step(self, *args, **kwargs):
        """
        Custom sanity check for Python packages
        """

        success, fail_msg = True, ''
        custom_commands = kwargs.pop('custom_commands', [])

        # load module early ourselves rather than letting parent sanity_check_step method do so,
        # since custom actions taken below require that environment is set up properly already
        # (especially when using --sanity-check-only)
        if not self.sanity_check_module_loaded:
            self.sanity_check_load_module(
                extension=kwargs.get('extension'),  # Deprecated for 6.0, let it show warning if passed
                extra_modules=kwargs.get('extra_modules'))

        # Must be called here since load_module is not called for every extension,
        # see also https://github.com/easybuilders/easybuild-easyblocks/issues/1877
        set_py_env_vars(self.log)

        if self.cfg.get('download_dep_fail', True):
            self.log.info("Detection of downloaded depdenencies enabled, checking output of installation command...")
            patterns = [
                'Downloading .*/packages/.*',  # setuptools
                r'Collecting .*',  # pip
            ]
            downloaded_deps = []
            for pattern in patterns:
                downloaded_deps.extend(re.compile(pattern, re.M).findall(self.install_cmd_output))

            if downloaded_deps:
                success = False
                fail_msg = "found one or more downloaded dependencies: %s" % ', '.join(downloaded_deps)
                self.sanity_check_fail_msgs.append(fail_msg)
        else:
            self.log.debug("Detection of downloaded dependencies not enabled")

        # Use directory usually containing the python packages by default
        # but only for stand-alone installations, not for extensions;
        # this is relevant for installations of Python packages for multiple Python versions (via multi_deps)
        # (we can not pass this via custom_paths, since then the %(pyshortver)s template value will not be resolved)
        if not self.is_extension:
            site_package_dir = os.path.join('lib', 'python%(pyshortver)s', 'site-packages')

            custom_paths_files = []
            if self.cfg.get('dummy_package', False):
                dist_info_name = self.name.replace('-', '_') + f'-{self.version}.dist-info'
                custom_paths_files.append(os.path.join(site_package_dir, dist_info_name, 'METADATA'))

            kwargs.setdefault('custom_paths', {
                'files': custom_paths_files,
                'dirs': [site_package_dir],
            })

        # make sure 'exts_filter' argument is defined, which is used for sanity check
        exts_sanity_filter = EXTS_FILTER_PYTHON_PACKAGES
        if self.cfg.get('dummy_package', False):
            exts_sanity_filter = EXTS_FILTER_DUMMY_PACKAGES

        if self.multi_python:
            # when installing for multiple Python versions, we must use 'python', not a full-path 'python' command!
            python_cmd = 'python'
            if 'exts_filter' not in kwargs:
                kwargs.update({'exts_filter': exts_sanity_filter})
        else:
            # 'python' is replaced by full path to active 'python' command
            # (which is required especially when installing with system Python)
            if self.python_cmd is None:
                self.prepare_python()
            python_cmd = self.python_cmd
            if 'exts_filter' not in kwargs:
                exts_filter = (exts_sanity_filter[0].replace('python', self.python_cmd), exts_sanity_filter[1])
                kwargs.update({'exts_filter': exts_filter})

        # inject extra '%(python)s' template value for use by sanity check commands
        self.cfg.template_values['python'] = python_cmd

        toplevel_params = {
            'sanity_pip_check': self.cfg.get('sanity_pip_check', True),
            'sanity_check_pip_list': self.cfg.get('sanity_check_pip_list'),
            'exts_formatter': self.cfg.get('exts_formatter'),
        }

        if self.is_extension:
            for key in toplevel_params:
                if self.master.cfg.get(key) is not None:
                    # If the main easyblock (e.g. PythonBundle) defines the variable
                    # we trust it does the 'pip check' or 'pip list' if requested and checks for mismatches
                    toplevel_params[key] = False
                    self.log.info(f"'{key}' disabled for {self.name} extension, "
                                  f"assuming that parent will take care of it")

        if toplevel_params['sanity_pip_check']:
            if not self.is_extension:
                # for stand-alone Python package installations (not part of a bundle of extensions),
                # the (fake or real) module file must be loaded at this point,
                # otherwise the Python package being installed is not "in view",
                # and we will overlook missing dependencies...
                loaded_modules = [x['mod_name'] for x in self.modules_tool.list()]
                if self.short_mod_name not in loaded_modules:
                    self.log.debug("Currently loaded modules: %s", loaded_modules)
                    raise EasyBuildError("%s module is not loaded, this should never happen...",
                                         self.short_mod_name)
            run_pip_check(python_cmd=python_cmd)

            unversioned_packages = self.cfg.get('unversioned_packages', [])
            pkgs = [(self.package_name, self.version)]
            if toplevel_params['sanity_check_pip_list'] is False:
                check_names_versions = False
            else:
                check_names_versions = True
            run_pip_list(
                pkgs, python_cmd=self.python_cmd, unversioned_packages=unversioned_packages,
                check_names_versions=check_names_versions, strict_check=toplevel_params['sanity_check_pip_list']
            )

        # ExtensionEasyBlock handles loading modules correctly for multi_deps, so we clean up fake_mod_data
        # and let ExtensionEasyBlock do its job
        if 'Python' in self.cfg["multi_deps"] and self.fake_mod_data:
            self.clean_up_fake_module(self.fake_mod_data)
            self.sanity_check_module_loaded = False

        for click_bin in self.click_autocomplete_bins:
            click_bin_nomin = click_bin.replace('-', '_')
            click_bin_envvar = click_bin_nomin.upper()
            custom_commands.append(
                f'_{click_bin_envvar}_COMPLETE=bash_source {click_bin} | grep _{click_bin_nomin}_completion'
            )

        kwargs['custom_commands'] = custom_commands
        parent_success, parent_fail_msg = super().sanity_check_step(*args, **kwargs)

        if parent_fail_msg:
            parent_fail_msg += ', '

        return (parent_success and success, parent_fail_msg + fail_msg)

    def make_module_extra(self, *args, **kwargs):
        """Add install path to PYTHONPATH"""
        txt = ''

        if self.should_use_ebpythonprefixes():
            path = ''  # EBPYTHONPREFIXES are relative to the install dir
            txt += self.module_generator.prepend_paths(EBPYTHONPREFIXES, path)
        elif self.require_python:
            self.set_pylibdirs()
            for path in self.all_pylibdirs:
                fullpath = os.path.join(self.installdir, path)
                # only extend $PYTHONPATH with existing, non-empty directories
                if os.path.exists(fullpath) and os.listdir(fullpath):
                    txt += self.module_generator.prepend_paths(PYTHONPATH, path)

        return super().make_module_extra(*args, **kwargs) + txt

    def _make_click_module_footer(self, click_bin):
        """Generate Click autocomplete script for module footer."""
        extra_footer = []
        if isinstance(self.module_generator, ModuleGeneratorTcl):
            self.log.debug("Adding Click autocomplete for '%s' in Tcl module", click_bin)
            extra_footer.append(click_tcl_autocomplete_script(click_bin))
        elif isinstance(self.module_generator, ModuleGeneratorLua):
            self.log.debug("Adding Click autocomplete for '%s' in Lua module", click_bin)
            extra_footer.append(click_lua_autocomplete_script(click_bin))
        else:
            self.log.warning("Not adding Click autocomplete for '%s' in unknown module syntax", click_bin)

        return extra_footer

    def make_module_footer(self):
        """
        Extend module footer with statements to set up shell completion for Click-based Python tools.
        """
        footer = super().make_module_footer()

        extra_footer = []
        for click_bin in self.click_autocomplete_bins:
            extra_footer += self._make_click_module_footer(click_bin)

        if extra_footer:
            extra_footer = '\n'.join(extra_footer)
            footer += '\n' + extra_footer + '\n'

        return footer
