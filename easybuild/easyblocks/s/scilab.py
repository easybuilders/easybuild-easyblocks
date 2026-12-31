##
# Copyright 2026-2026 Ghent University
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
EasyBuild support for building and installing Scilab, implemented as an easyblock

Scilab's build expects its Java third-party libraries (JARs), their JNI libraries and the web assets
used by SciNotes and the help browser to be staged in the source tree (thirdparty/, lib/thirdparty/ and
thirdparty/web/) before running configure. Upstream downloads a prebuilt bundle of these; this easyblock
stages them instead from:
* JARs from Maven Central, listed in the 'maven_jars' easyconfig parameter;
* any other JAR listed in 'sources' (for example JOGL from jogamp.org);
* the sources of the Java libraries that Scilab ships its own builds of (jgraphx, flexdock, jrosetta),
  as packaged by Debian, which are compiled here;
* npm packages providing the web assets, listed in the 'npm_assets' easyconfig parameter.

@author: Simon Pinches (ITER Organization)
"""
import glob
import os
import re
import zipfile

from easybuild.easyblocks.generic.configuremake import ConfigureMake
from easybuild.framework.easyconfig import CUSTOM
from easybuild.tools import LooseVersion
from easybuild.tools.build_log import EasyBuildError
from easybuild.tools.environment import setvar
from easybuild.tools.filetools import apply_regex_substitutions, copy_dir, copy_file, extract_file, mkdir
from easybuild.tools.filetools import read_file, remove_file, write_file
from easybuild.tools.modules import get_software_root, get_software_version
from easybuild.tools.run import run_shell_cmd
from easybuild.tools.systemtools import get_shared_lib_ext

MAVEN_CENTRAL = 'https://repo1.maven.org/maven2'
NPM_REGISTRY = 'https://registry.npmjs.org'

# subdirectories of the build directory where JAR and npm sources are put
JARS_SUBDIR = 'jars'
NPM_SUBDIR = 'npm'

# Java libraries that Scilab ships its own builds of, built from (Debian-packaged) sources;
# 'dir' is a glob pattern for the extracted source directory, of which the version is the last '-' field.
# For each JAR: source roots (all *.java files are compiled, other files are copied as resources),
# extra resource directories, JARs (in the build directory) on the class path and files to leave out.
JAVA_SOURCE_LIBS = [
    {
        'dir': 'libjgraphx-java-*',
        'jars': [
            {'name': 'jgraphx-{version}.jar', 'src': ['src']},
        ],
    },
    {
        'dir': 'libflexdock-java-*',
        'jars': [
            {
                'name': 'flexdock-{version}.jar',
                'src': [os.path.join('src', 'java', x)
                        for x in ['core', 'view', 'plaf', 'perspective', 'drag', 'dockbar']],
                'resources': [os.path.join('resources', 'core'), os.path.join('resources', 'plaf')],
                'classpath': [os.path.join(JARS_SUBDIR, x) for x in ['skinlf-*.jar', 'jgoodies-looks-*.jar']],
                'exclude': [os.path.join('org', 'flexdock', 'util', 'dev-props.properties')],
            },
        ],
    },
    {
        'dir': 'jrosetta-*',
        'jars': [
            {
                'name': 'jrosetta-API-{version}.jar',
                'src': [os.path.join('modules', 'jrosetta-api', 'src', 'main', 'java')],
                'resources': [os.path.join('modules', 'jrosetta-api', 'src', 'main', 'resources')],
            },
            {
                'name': 'jrosetta-engine-{version}.jar',
                'src': [os.path.join('modules', 'jrosetta-engine', 'src', 'main', 'java')],
                'resources': [os.path.join('modules', 'jrosetta-engine', 'src', 'main', 'resources')],
                'classpath': ['jrosetta-API-{version}.jar'],
            },
        ],
    },
]

# files of the npm packages that Scilab uses, relative to the package root (LICENSE* files are always copied)
NPM_ASSET_FILES = {
    'dompurify': ['dist/purify.min.js'],
    'highlightjs': ['highlight.min.js'],
    'jquery': ['dist/jquery.min.js', 'dist/jquery.min.map'],
    'marked': ['lib/marked.umd.js'],
    'mathjax': ['es5/tex-mml-svg.js'],
    'monaco-editor': ['min/vs'],
}

# Scilab startup hook that loads the toolboxes listed in $SCILAB_TOOLBOXES
TOOLBOXES_ENV_VAR = 'SCILAB_TOOLBOXES'
TOOLBOXES_SCE = 'toolboxes_from_env.sce'
TOOLBOXES_SCE_TXT = """// Load the toolboxes listed in $%(var)s (added by EasyBuild)
%%tbx = strsplit(getenv("%(var)s", ""), ":");
for %%k = 1:size(%%tbx, "*")
    if %%tbx(%%k) <> "" & isfile(%%tbx(%%k) + "/loader.sce") then
        exec(%%tbx(%%k) + "/loader.sce", -1);
    end
end
clear %%tbx %%k;
""" % {'var': TOOLBOXES_ENV_VAR}


class EB_Scilab(ConfigureMake):
    """Support for building and installing Scilab."""

    @staticmethod
    def extra_options(extra_vars=None):
        """Custom easyconfig parameters for Scilab."""
        extra_vars = ConfigureMake.extra_options(extra_vars)
        extra_vars.update({
            'java_release': ['11', "Java release to compile the Java third-party libraries for (javac --release)",
                             CUSTOM],
            'maven_jars': [[], "List of JARs to download from Maven Central, as tuples "
                               "(group ID, artifact ID, version[, classifier])", CUSTOM],
            'npm_assets': [[], "List of web assets to download from the npm registry, as tuples "
                               "(name, npm package, version[, list of files to use])", CUSTOM],
        })
        # the help pages are built with the binaries built by 'all': do not build them in parallel
        extra_vars['build_cmd_targets'][0] = ['all', 'help']
        return extra_vars

    def __init__(self, *args, **kwargs):
        """Constructor: add the JARs and web assets to the list of sources."""
        super().__init__(*args, **kwargs)

        # copy EasyConfig instance before we make changes to it
        self.cfg = self.cfg.copy()

        sources = []
        for jar_spec in self.cfg['maven_jars']:
            if len(jar_spec) == 3:
                (group, artifact, version), classifier = jar_spec, None
            elif len(jar_spec) == 4:
                group, artifact, version, classifier = jar_spec
            else:
                raise EasyBuildError("Invalid entry in maven_jars, expected (group, artifact, version"
                                     "[, classifier]): %s", jar_spec)
            sources.append({
                'source_urls': ['/'.join([MAVEN_CENTRAL, group.replace('.', '/'), artifact, version])],
                'filename': f'{artifact}-{version}' + (f'-{classifier}' if classifier else '') + '.jar',
            })

        for asset_spec in self.cfg['npm_assets']:
            if len(asset_spec) not in (3, 4):
                raise EasyBuildError("Invalid entry in npm_assets, expected (name, npm package, version"
                                     "[, files]): %s", asset_spec)
            name, package, version = asset_spec[:3]
            sources.append({
                'source_urls': ['/'.join([NPM_REGISTRY, package, '-'])],
                'download_filename': f"{package.split('/')[-1]}-{version}.tgz",
                'filename': f'{name}-{version}.tgz',
                'extract_cmd': f"mkdir -p {NPM_SUBDIR}/{name} && tar xzf %s -C {NPM_SUBDIR}/{name} "
                               "--strip-components=1",
            })
        self.cfg.update('sources', sources)

        # JAR files are not extracted, only collected
        jar_extract_cmd = f"mkdir -p {JARS_SUBDIR} && cp %s {JARS_SUBDIR}/"
        new_sources = []
        for source in self.cfg['sources']:
            if isinstance(source, str) and source.endswith('.jar'):
                source = {'filename': source, 'extract_cmd': jar_extract_cmd}
            elif isinstance(source, dict) and source.get('filename', '').endswith('.jar'):
                source.setdefault('extract_cmd', jar_extract_cmd)
            new_sources.append(source)
        self.cfg['sources'] = new_sources

        self.thirdparty_dir = None
        self.lib_thirdparty_dir = None

    def _build_java_lib(self, src_dir, version, jar_spec):
        """Compile the sources of a Java third-party library, and package them in a JAR file."""
        jar_name = jar_spec['name'].format(version=version)
        classes_dir = os.path.join(self.builddir, 'javabuild', jar_name[:-len('.jar')])
        mkdir(classes_dir, parents=True)

        java_files = []
        for src_root in [os.path.join(src_dir, x) for x in jar_spec['src']]:
            if not os.path.isdir(src_root):
                raise EasyBuildError("Source directory for %s not found: %s", jar_name, src_root)
            for dirpath, _, filenames in os.walk(src_root):
                for filename in filenames:
                    path = os.path.join(dirpath, filename)
                    if filename.endswith('.java'):
                        java_files.append(path)
                    else:
                        copy_file(path, os.path.join(classes_dir, os.path.relpath(path, src_root)))
        for res_dir in jar_spec.get('resources', []):
            copy_dir(os.path.join(src_dir, res_dir), classes_dir, dirs_exist_ok=True)
        for path in jar_spec.get('exclude', []):
            remove_file(os.path.join(classes_dir, path))

        # class path entries are relative to the build directory (JARs from sources) or to thirdparty
        classpath = []
        for pattern in jar_spec.get('classpath', []):
            pattern = pattern.format(version=version)
            matches = glob.glob(os.path.join(self.builddir, pattern))
            matches = matches or glob.glob(os.path.join(self.thirdparty_dir, pattern))
            if not matches:
                raise EasyBuildError("No JAR found for class path entry %s of %s", pattern, jar_name)
            classpath.extend(matches)

        # pass the list of source files in an argument file, to avoid a too long command line
        argfile = os.path.join(self.builddir, 'javabuild', jar_name + '.sources')
        write_file(argfile, '\n'.join(java_files))
        cmd = ['javac', '-nowarn', '--release', str(self.cfg['java_release']), '-encoding', 'UTF-8']
        if classpath:
            cmd.extend(['-cp', ':'.join(classpath)])
        cmd.extend(['-d', classes_dir, '@' + argfile])
        run_shell_cmd(' '.join(cmd))
        run_shell_cmd(f"jar cf {os.path.join(self.thirdparty_dir, jar_name)} -C {classes_dir} .")

    def _extract_native_libs(self, jar):
        """Extract the JNI libraries contained in a JAR into lib/thirdparty"""
        shlib_ext = get_shared_lib_ext()
        jar_name = os.path.basename(jar)
        with zipfile.ZipFile(jar) as zip_file:
            for member in zip_file.namelist():
                filename = os.path.basename(member)
                if filename.endswith('.' + shlib_ext):
                    self.log.info("Extracting %s from %s", member, jar_name)
                    write_file(os.path.join(self.lib_thirdparty_dir, filename), zip_file.read(member))
                elif filename.endswith(('.tar.gz', '.tgz', '.tar.xz', '.tar.bz2')):
                    # natives packaged as a tarball (JCEF): unpack it in a subdirectory named after the JAR
                    target_dir = os.path.join(self.lib_thirdparty_dir, jar_name.split('-natives-')[0])
                    mkdir(target_dir, parents=True)
                    tarball = os.path.join(self.builddir, filename)
                    write_file(tarball, zip_file.read(member))
                    self.log.info("Extracting %s from %s into %s", member, jar_name, target_dir)
                    extract_file(tarball, target_dir, change_into_dir=False)
                    remove_file(tarball)

    def stage_thirdparty(self):
        """Stage the Java third-party libraries and web assets where Scilab's configure looks for them."""
        self.thirdparty_dir = os.path.join(self.start_dir, 'thirdparty')
        self.lib_thirdparty_dir = os.path.join(self.start_dir, 'lib', 'thirdparty')
        web_dir = os.path.join(self.thirdparty_dir, 'web')
        for path in (self.thirdparty_dir, self.lib_thirdparty_dir, web_dir):
            mkdir(path, parents=True)

        # JARs from sources: native libraries go to lib/thirdparty, the others to thirdparty
        for jar in sorted(glob.glob(os.path.join(self.builddir, JARS_SUBDIR, '*.jar'))):
            jar_name = os.path.basename(jar)
            if '-natives-' not in jar_name:
                # rename the JCEF JAR to the CEF version, as Scilab's 'ant download' does
                target = re.sub(r'^jcef-api-.*\+cef-([0-9]+\.[0-9]+\.[0-9]+)\+.*\.jar$', r'jcef-\1.jar', jar_name)
                copy_file(jar, os.path.join(self.thirdparty_dir, target))
            # some JARs (e.g. JavaFX) contain native libraries next to the Java classes
            self._extract_native_libs(jar)

        # Java libraries built from sources
        for lib in JAVA_SOURCE_LIBS:
            src_dirs = [x for x in glob.glob(os.path.join(self.builddir, lib['dir'])) if os.path.isdir(x)]
            if not src_dirs:
                self.log.info("No sources found for %s, not building it", lib['dir'])
                continue
            if len(src_dirs) > 1:
                raise EasyBuildError("Found multiple source directories for %s: %s", lib['dir'], src_dirs)
            src_dir = src_dirs[0]
            version = os.path.basename(src_dir).split('-')[-1]
            for jar_spec in lib['jars']:
                self._build_java_lib(src_dir, version, jar_spec)

        # web assets
        for asset_spec in self.cfg['npm_assets']:
            name, _, version = asset_spec[:3]
            files = asset_spec[3] if len(asset_spec) > 3 else NPM_ASSET_FILES.get(name)
            if files is None:
                raise EasyBuildError("No list of files known for npm asset %s, please specify it in npm_assets",
                                     name)
            package_dir = os.path.join(self.builddir, NPM_SUBDIR, name)
            target_dir = os.path.join(web_dir, name)
            mkdir(target_dir, parents=True)
            paths = [os.path.join(package_dir, x) for x in files] + glob.glob(os.path.join(package_dir, 'LICENSE*'))
            for path in paths:
                target = os.path.join(target_dir, os.path.basename(path))
                if os.path.isdir(path):
                    copy_dir(path, target)
                elif os.path.isfile(path):
                    copy_file(path, target)
                else:
                    raise EasyBuildError("File %s not found in npm package %s", path, name)
            write_file(os.path.join(target_dir, 'version.txt'), version + '\n')

    def fix_sources(self):
        """Prepare the Scilab sources for the build."""
        # source archives of release tags have a branch name as version: set the release version, as upstream's CI
        scilab_version = f'scilab-{self.version}'
        apply_regex_substitutions(os.path.join(self.start_dir, 'modules', 'core', 'includes', 'version.h.in'), [
            (r'(SCI_VERSION_STRING) .*', rf'\1 "{scilab_version}"'),
            (r'(SCI_VERSION_WIDE_STRING) .*', rf'\1 L"{scilab_version}"'),
        ], match_all=True)
        write_file(os.path.join(self.start_dir, 'Version.incl'), f'SCIVERSION={scilab_version}\n')

        # Tcl 9 reads scripts as (strict) UTF-8: convert the ones that are still in ISO-8859-1
        for dirpath, _, filenames in os.walk(os.path.join(self.start_dir, 'modules')):
            for filename in filenames:
                if filename.endswith('.tcl'):
                    path = os.path.join(dirpath, filename)
                    txt = read_file(path, mode='rb')
                    try:
                        txt.decode('utf-8')
                    except UnicodeDecodeError:
                        self.log.info("Converting %s from ISO-8859-1 to UTF-8", path)
                        write_file(path, txt.decode('iso-8859-1').encode('utf-8'))

    def configure_step(self):
        """Stage third-party components and configure Scilab with the available dependencies."""
        self.stage_thirdparty()
        self.fix_sources()

        setvar('BLAS_LIBS', os.getenv('LIBBLAS', ''))
        setvar('LAPACK_LIBS', os.getenv('LIBLAPACK', ''))

        opts = ['--disable-static-system-lib', '--disable-ccache']

        java_root = get_software_root('Java')
        if java_root:
            opts.append(f'--with-jdk={java_root}')
            ant_root = get_software_root('ant')
            if ant_root:
                opts.append(f'--with-ant={ant_root}')
        else:
            opts.append('--without-gui')

        # dependencies with --with-<x>-include and --with-<x>-library options
        for dep, names in [
            ('arpack-ng', ['arpack']),
            ('FFTW', ['fftw']),
            ('HDF5', ['hdf5']),
            ('libarchive', ['libarchive']),
            ('MATIO', ['matio']),
            ('SuiteSparse', ['umfpack', 'klu']),
            ('Tcl', ['tcl']),
            ('Tk', ['tk']),
        ]:
            root = get_software_root(dep)
            if root:
                for name in names:
                    if name != 'arpack':  # there is no --with-arpack-include
                        opts.append(f'--with-{name}-include={os.path.join(root, "include")}')
                    opts.append(f'--with-{name}-library={os.path.join(root, "lib")}')
        if not get_software_root('FFTW'):
            opts.append('--without-fftw')
        if not (get_software_root('Tcl') and get_software_root('Tk')):
            opts.append('--without-tk')

        for dep, opt in [('cURL', 'curl'), ('libxml2', 'libxml2')]:
            root = get_software_root(dep)
            if root:
                opts.append(f'--with-{opt}={root}')
        for dep, opt in [('CppServer', 'cppserver'), ('Eigen', 'eigen-include')]:
            root = get_software_root(dep)
            if root:
                opts.append(f'--with-{opt}={os.path.join(root, "include")}')

        # Modelica support needs OCaml
        if not get_software_root('OCaml'):
            opts.append('--without-modelica')

        # options from the easyconfig come last, so they take precedence
        self.cfg['configopts'] = ' '.join(opts + [self.cfg['configopts']])

        super().configure_step()

    def install_step(self):
        """Install Scilab, with the Java third-party components."""
        super().install_step()

        # Java third-party components, referenced from etc/classpath.xml and etc/librarypath.xml
        copy_dir(self.thirdparty_dir, os.path.join(self.installdir, 'thirdparty'), symlinks=True)
        copy_dir(self.lib_thirdparty_dir, os.path.join(self.installdir, 'lib', 'thirdparty'), symlinks=True,
                 dirs_exist_ok=True)

        etc_dir = os.path.join(self.installdir, 'share', 'scilab', 'etc')

        # configure records the absolute paths of the JARs in the build directory: make them relative to $SCILAB
        classpath_xml = os.path.join(etc_dir, 'classpath.xml')
        build_paths = {os.path.join(x, '') for x in (self.start_dir, os.path.realpath(self.start_dir))}
        apply_regex_substitutions(classpath_xml, [(re.escape(x), '$SCILAB/../../') for x in build_paths])
        if any(x in read_file(classpath_xml) for x in [self.builddir, os.path.realpath(self.builddir)]):
            raise EasyBuildError("Build directory still referenced in %s", classpath_xml)

        # Java >= 24 warns at every start about System.loadLibrary from unnamed modules: allow it explicitly
        java_version = get_software_version('Java')
        if java_version and LooseVersion(java_version) >= LooseVersion('24'):
            apply_regex_substitutions(os.path.join(etc_dir, 'jvm_options.xml'), [
                (r'^(\s*)(<option value="-Xshare:off"/>)',
                 r'\1\2\n\1<option value="--enable-native-access=ALL-UNNAMED"/>'),
            ], on_missing_match='error')

        # load the toolboxes listed in $SCILAB_TOOLBOXES (colon-separated directories that hold a loader.sce),
        # so that a toolbox module only has to prepend its directory to that variable;
        # this must run at top level, since a loader executed inside a function only defines local libraries
        write_file(os.path.join(etc_dir, TOOLBOXES_SCE), TOOLBOXES_SCE_TXT)
        apply_regex_substitutions(os.path.join(etc_dir, 'scilab.start'), [
            (r'^(clear loadContrib;)$', rf'\1\nexec(SCI + "/etc/{TOOLBOXES_SCE}", -1);'),
        ], on_missing_match='error')

    def sanity_check_step(self):
        """Custom sanity check for Scilab."""
        shlib_ext = get_shared_lib_ext()
        custom_paths = {
            'files': [os.path.join('bin', x) for x in ['scilab', 'scilab-cli', 'scilab-adv-cli', 'scinotes', 'xcos']] +
            [os.path.join('lib', 'scilab', f'libscilab.{shlib_ext}'),
             os.path.join('share', 'scilab', 'etc', 'classpath.xml'),
             os.path.join('share', 'scilab', 'etc', TOOLBOXES_SCE)],
            'dirs': ['include/scilab', 'share/scilab/modules', 'thirdparty', 'lib/thirdparty'],
        }

        scilab_version = f'scilab-{self.version}'
        custom_commands = [
            f"scilab-cli -nb -quit -e 'assert_checkequal(getversion(), \"{scilab_version}\"); exit(0)'",
            "scilab-cli -nb -quit -e 'A = rand(50, 50); assert_checktrue(norm(A * inv(A) - eye(A)) < 1e-8); exit(0)'",
        ]
        if get_software_root('Java'):
            # start the JVM (Java/Scilab interface); without DISPLAY, so that no Swing desktop is started
            custom_commands.append("env -u DISPLAY scilab-adv-cli -nb -quit "
                                   "-e 'jimport java.lang.System; disp(System.getProperty(\"java.version\")); "
                                   "exit(0)'")

        super().sanity_check_step(custom_paths=custom_paths, custom_commands=custom_commands)
