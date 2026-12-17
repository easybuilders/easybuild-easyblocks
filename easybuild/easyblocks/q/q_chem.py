"""
EasyBuild support for installing Q-Chem from the offline installation package,
implemented as an easyblock
"""
import os

from easybuild.easyblocks.generic.binary import Binary
from easybuild.tools.build_log import EasyBuildError
from easybuild.tools.filetools import write_file
from easybuild.tools.run import run_shell_cmd


class EB_Q_minus_Chem(Binary):
    """Support for installing Q-Chem by running its interactive installer qcinstall.sh."""

    def __init__(self, *args, **kwargs):
        """Reject Binary options that this easyblock does not support."""
        super().__init__(*args, **kwargs)
        for opt in ('install_cmd', 'install_cmds', 'staged_install'):
            if self.cfg[opt]:
                raise EasyBuildError(f"Easyconfig parameter '{opt}' is not supported "
                                     "by the custom easyblock for Q-Chem")

    def install_step(self):
        """Run qcinstall.sh from the offline package (start dir), answering its questions."""
        # an existing version.txt of the same major.minor version makes the installer skip
        # license registration, which would send registration data to q-chem.com
        write_file(os.path.join(self.installdir, 'version.txt'), self.version + '\n')
        # an existing shellvar.txt with QCSCRATCH and QCRSH skips the runtime environment questions;
        # QCSCRATCH is left empty as it is set per user by the module
        write_file(os.path.join(self.installdir, 'config', 'shellvar.txt'), "QCSCRATCH\nQCRSH ssh\n")

        qa = [
            (r"Please specify the path of the new Q-Chem (installation )?directory,\s+"
             r"(or type 'x' to exit|type 'x' to exit program, <Enter> to use \(/usr/local/qchem\))\s*>",
             self.installdir),
            # installdir is not empty because of the files written above
            (r"Press <Enter> or 'y' to confirm, 'n' to reselect, 'x' to exit\s*>", 'y'),
            (r"(?P<pkg>\d+) -- Linux 64-bit shared-memory version[^>]*"
             r"Please choose package to install or press 'x' to exit \[1-\d+\]\s*>", '%(pkg)s'),
            # keep default
            (r"Please specify a default value for MEM_TOTAL in megabytes \[\d+\]\s*>", ''),
        ]
        no_qa = [r"downloading and installing \S+ version \d+"]

        # unexpected questions make the installer wait for input: fail after the default qa_timeout
        cmd = ' '.join([self.cfg['preinstallopts'], './qcinstall.sh --with-wget=nointernet', self.cfg['installopts']])
        run_shell_cmd(cmd, qa_patterns=qa, qa_wait_patterns=no_qa)
