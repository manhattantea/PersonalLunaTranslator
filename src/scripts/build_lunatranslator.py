import os, sys, re
import shutil
import subprocess, time
import hashlib

rootDir = os.path.dirname(__file__)
if not rootDir:
    rootDir = os.path.abspath(".")
else:
    rootDir = os.path.abspath(rootDir)
rootthisfiledir = rootDir


absthisfile = os.path.join(rootthisfiledir, os.path.basename(__file__))

rootDir = os.path.abspath(os.path.join(rootDir, ".."))

originmakedirs = os.makedirs


def fuckmakedirs(*a, **kw):
    try:
        originmakedirs(*a, **kw)
    except:
        pass


os.makedirs = fuckmakedirs


def fuckmove(src, tgt):
    print(src, tgt)
    try:
        shutil.move(src, tgt)
    except:
        try:
            shutil.copy(src, tgt)
        except:
            shutil.copytree(src, tgt)


pluginDirs = ["DLL32", "DLL64"]

localeEmulatorFile = "https://github.com/xupefei/Locale-Emulator/releases/download/v2.5.0.1/Locale.Emulator.2.5.0.1.zip"
LocaleRe = "https://github.com/InWILL/Locale_Remulator/releases/download/v1.6.0/Locale_Remulator.1.6.0.zip"

"https://web.archive.org/web/20220828191750/https://curl.se/windows/dl-7.84.0_9/curl-7.84.0_9-win32-mingw.zip"
curlFile32xp = "https://web.archive.org/web/20220101212640if_/https://curl.se/windows/dl-7.80.0/curl-7.80.0-win32-mingw.zip"
curlFile32 = "https://web.archive.org/web/20260102155019if_/https://curl.se/windows/dl-8.8.0_3/curl-8.8.0_3-win32-mingw.zip"
curlFile64 = "https://web.archive.org/web/20260106011529if_/https://curl.se/windows/dl-8.8.0_3/curl-8.8.0_3-win64-mingw.zip"


def download_file(url, dest_dir=".", filename=None):
    target_name = filename or url.rstrip("/").split("/")[-1]
    originmakedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, target_name)

    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
        print(f"Using cached download: {dest_path}")
        return dest_path

    cmd = [
        "curl",
        "--fail",
        "--location",
        "--retry",
        "3",
        "--retry-delay",
        "2",
        "-C",
        "-",
        "-o",
        dest_path,
        url,
    ]
    try:
        subprocess.run(cmd, check=True)
    except Exception:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        raise
    return dest_path


def extract_archive(archive_path, out_dir=None):
    cmd = ["7z", "x", "-y"]
    if out_dir:
        cmd.append(f"-o{out_dir}")
    cmd.append(archive_path)
    subprocess.run(cmd, check=True)


def downloadcopylibcurl(which, to):
    urls1 = {"32": curlFile32, "64": curlFile64, "xp": curlFile32xp}
    urls2 = {
        "32": "https://github.com/HIllya51/LunaTranslator/releases/latest/download/LunaTranslator_x86_win7.zip",
        "64": "https://github.com/HIllya51/LunaTranslator/releases/latest/download/LunaTranslator_x64.zip",
        "xp": "https://github.com/HIllya51/LunaTranslator/releases/latest/download/LunaTranslator_x86_winxp.zip",
    }
    for urls in (urls1, urls2):
        os.chdir(rootDir)
        url = urls[which]
        try:
            archive_path = download_file(url, os.path.join(rootDir, "scripts/temp"))
            extract_archive(archive_path, os.path.join(rootDir, "scripts/temp"))
        except Exception as exc:
            print(f"Failed to fetch libcurl from {url}: {exc}")
            continue
        outputDirName32 = url.split("/")[-1].replace(".zip", "")
        for _dir, _, _fs in os.walk(f"scripts/temp/{outputDirName32}"):
            for _f in _fs:
                if _f in ("libcurl.dll", "libcurl-x64.dll"):
                    shutil.copy2(os.path.join(_dir, _f), to)
                    return
    raise RuntimeError(f"Failed to download libcurl for {which}")


availableLocales = ["cht", "en", "ja", "ko", "ru", "zh"]

myfiles = [
    "files/DLL32/CVUtils.dll",
    "files/DLL64/CVUtils.dll",
    "files/DLL32/NativeUtils.dll",
    "files/DLL64/NativeUtils.dll",
    "files/LunaHook/LunaHook32.dll",
    "files/LunaHook/LunaHook64.dll",
    "files/LunaHook/LunaHost32.dll",
    "files/LunaHook/LunaHost64.dll",
    "files/LunaSubprocess32.exe",
    "files/LunaSubprocess64.exe",
    "LunaTranslator.exe",
    "LunaTranslator_admin.exe",
]


def createPluginDirs():
    os.chdir(rootDir + "\\files")
    for pluginDir in pluginDirs:
        if not os.path.exists(pluginDir):
            os.mkdir(pluginDir)
    os.chdir(rootDir)


def move_directory_contents(source_dir, destination_dir):
    contents = os.listdir(source_dir)

    for item in contents:
        if item == ".git":
            continue
        item_path = os.path.join(source_dir, item)
        try:
            fuckmove(item_path, destination_dir)
        except:
            for k in os.listdir(item_path):
                fuckmove(
                    os.path.join(item_path, k), os.path.join(destination_dir, item)
                )


def downloadmapie():
    os.chdir(rootDir)
    archive_path = download_file(
        "https://github.com/HIllya51/Magpie/releases/download/common/magpie.zip",
        os.path.join(rootDir, "scripts/temp"),
    )
    staging_dir = os.path.join(rootDir, "scripts/temp/magpie_extract")
    extract_archive(archive_path, staging_dir)
    shutil.copytree(
        os.path.join(staging_dir, "Magpie"),
        os.path.join(rootDir, "files/Magpie"),
        dirs_exist_ok=True,
    )


def downloadlr():
    os.chdir(rootDir)
    archive_path = download_file(LocaleRe, os.path.join(rootDir, "scripts/temp"))
    extract_archive(archive_path, os.path.join(rootDir, "scripts/temp"))
    base = LocaleRe.split("/")[-1]
    fn = os.path.splitext(base)[0]
    os.makedirs("files/Locale/Locale_Remulator")

    for f in [
        "LRHookx64.dll",
        "LRHookx32.dll",
        # "LRConfig.xml",
        "LRProc.exe",
        "LRSubMenus.dll",
    ]:
        shutil.copy2(
            os.path.join("scripts/temp", fn, f), "files/Locale/Locale_Remulator"
        )


def downloadLocaleEmulator():
    os.chdir(rootDir)
    archive_path = download_file(
        localeEmulatorFile, os.path.join(rootDir, "scripts/temp")
    )
    le_dir = os.path.join(rootDir, "scripts/temp/LocaleEmulator")
    extract_archive(archive_path, le_dir)

    p = subprocess.Popen(os.path.join(le_dir, "LEInstaller.exe"))
    deadline = time.monotonic() + 15.0
    common_dll = os.path.join(le_dir, "LECommonLibrary.dll")
    try:
        while not os.path.exists(common_dll):
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out waiting for LEInstaller.exe")
            time.sleep(0.1)
    finally:
        p.kill()

    os.makedirs("files/Locale/Locale.Emulator")
    for f in [
        "LoaderDll.dll",
        "LocaleEmulator.dll",
        "LEProc.exe",
        # "LEConfig.xml",
        "LECommonLibrary.dll",
    ]:
        shutil.copy2(os.path.join(le_dir, f), "files/Locale/Locale.Emulator")


def downloadNtlea():
    os.chdir(rootDir)
    ntleaFile = (
        "https://github.com/zxyacb/ntlea/releases/download/0.46/ntleas046_x64.7z"
    )
    archive_path = download_file(ntleaFile, os.path.join(rootDir, "scripts/temp"))
    ntlea_dir = os.path.join(rootDir, "scripts/temp/ntlea")
    extract_archive(archive_path, ntlea_dir)

    os.makedirs("files/Locale/ntleas046_x64")
    for arch_dir in ("x86", "x64"):
        src_dir = os.path.join(ntlea_dir, arch_dir)
        if not os.path.isdir(src_dir):
            raise FileNotFoundError(
                f"Expected extracted ntlea directory missing: {src_dir}"
            )
        shutil.copytree(
            src_dir,
            f"files/Locale/ntleas046_x64/{arch_dir}",
            dirs_exist_ok=True,
        )


def downloadCurl(target):
    if 0 and target == "winxp":
        downloadcopylibcurl("xp", "files/DLL32")
        return
    downloadcopylibcurl("xp", "files/DLL32")
    downloadcopylibcurl("64", "files/DLL64")


def downloadOCRModel():
    os.chdir(rootDir)
    link = "https://lunatranslator.org/r2/luna/ocr_models_v6/jazhchten.zip"
    archive_path = download_file(link, os.path.join(rootDir, "scripts/temp"))
    with open(archive_path, "rb") as ff:
        md5 = hashlib.md5(ff.read()).hexdigest()
    target_dir = os.path.join(rootDir, "files/ocrmodel", md5)
    originmakedirs(target_dir, exist_ok=True)
    extract_archive(archive_path, target_dir)
    os.chdir(rootDir)


def get_cmake_args(arch, target):

    archA = ("win32", "x64")[arch == "x64"]
    if target == "win10":
        config = "-DWIN10ABOVE=ON"
    elif target == "win7":
        config = "-DWIN10ABOVE=OFF"
    elif target == "winxp":
        config = "-DWINXP=ON -DWIN10ABOVE=OFF"
    if 0:
        vsver = (
            "Visual Studio 17 2022" if target == "winxp" else "Visual Studio 18 2026"
        )
        Tool = "v141_xp" if target == "winxp" else f"host={arch}"
    else:
        vsver = "Visual Studio 18 2026"
        Tool = f"host={arch}"
    args = f'-G "{vsver}" -A {archA} -T {Tool}'
    return config, args


def loop_parse_file(target):
    if target == "winxp":
        os.system(f"{sys.executable} -m pip install pefile")

    targetversion = {
        "MajorOperatingSystemVersion": 5,
        "MinorOperatingSystemVersion": 1,
        "MajorSubsystemVersion": 5,
        "MinorSubsystemVersion": 1,
    }
    for _dir, _, _fs in os.walk("builds"):
        print(_dir, _fs)
        for _f in _fs:
            ff = os.path.join(_dir, _f)
            if os.path.splitext(ff)[1].lower() not in (".dll", ".exe"):
                os.remove(ff)
            elif target == "winxp":
                import pefile, tempfile

                temp_dir = tempfile.gettempdir()
                tempf = os.path.join(temp_dir, os.path.basename(ff))
                shutil.copy(ff, tempf)
                p = pefile.PE(tempf)
                for headerName in ("OPTIONAL_HEADER", "FILE_HEADER", "DOS_HEADER"):
                    if not hasattr(p, headerName):
                        continue
                    h = getattr(p, headerName)

                    for k, v in targetversion.items():
                        try:
                            setattr(h, k, v)
                        except:
                            pass
                p.write(ff)


def buildhook(arch, target, hookonly=False):

    os.chdir("NativeImpl/LunaHook")

    config, args = get_cmake_args(arch, target)
    subprocess.run(
        f"cmake {config} -DBUILD_HOST=OFF ./CMakeLists.txt {args} -B ./build/{arch}_{target}_2",
        check=True,
    )
    subprocess.run(
        f"cmake --build ./build/{arch}_{target}_2 --config Release --target ALL_BUILD -j {os.cpu_count()}",
        check=True,
    )
    if hookonly:
        return
    if target != "win10":
        config += " -DUSE_VC_LTL=ON "
    subprocess.run(
        f"cmake {config} -DBUILD_HOOK=OFF ./CMakeLists.txt {args} -B ./build/{arch}_{target}_1",
        check=True,
    )
    subprocess.run(
        f"cmake --build ./build/{arch}_{target}_1 --config Release --target ALL_BUILD -j {os.cpu_count()}",
        check=True,
    )
    loop_parse_file(target)


def buildPlugins(arch, target, configx="", sexe=False):
    os.chdir(rootDir + "/NativeImpl")
    config, args = get_cmake_args(arch, target)

    sysver = " -DCMAKE_SYSTEM_VERSION=10.0.26621.0 "

    if arch == "x86" and target == "win10":
        # 对于64位会使用自带的vcrt，win7/xp会静态编译，仅win10 LunaSubprocess32这个文件可能会缺少vcrt，因此把它也静态编译以避免无法运行导致注入失败。
        config += " -DSTATIC_FORCE=ON"
    config += configx
    if sexe:
        config += " -DBUILD_S_EXE_ONLY=ON"
    subprocess.run(
        f"cmake {config} ./CMakeLists.txt {args} -B ./build/{arch}_{target} {sysver}",
        check=True,
    )
    subprocess.run(
        f"cmake --build ./build/{arch}_{target} --config Release --target ALL_BUILD -j {os.cpu_count()}",
        check=True,
    )
    loop_parse_file(target)
    os.chdir(rootDir)


def downloadalls(target):
    os.chdir(rootDir)
    os.makedirs("scripts/temp")
    createPluginDirs()
    downloadNtlea()
    downloadCurl(target)
    downloadLocaleEmulator()
    downloadlr()
    if 0 and target == "winxp":
        return
    downloadmapie()
    downloadOCRModel()


if __name__ == "__main__":
    os.chdir(rootDir)

    if sys.argv[1] == "download":
        downloadalls(sys.argv[2] if len(sys.argv) >= 3 else "")
    elif sys.argv[1] == "loadversion":
        with open("version.txt", "r", encoding="utf8") as ff:
            spl = ff.read().strip().split(".")
            if len(spl) == 3:
                spl.append(0)
            version_major, version_minor, version_patch, version_revison = spl
            versionstring = f"v{version_major}.{version_minor}.{version_patch}"
            if int(version_revison):
                versionstring += f".{version_revison}"
            print("version=" + versionstring)
            exit()
    elif sys.argv[1] == "cpp":
        if sys.argv[-1] != "0":
            argv = sys.argv.copy()
            argv.append("0")
            argv[0] = absthisfile

            argv[2] = "x86"
            argv.insert(len(argv) - 1, str(int(argv[2] != sys.argv[2])))
            subprocess.run([sys.executable, *argv], check=True)
            argv[2] = "x64"
            argv[4] = str(int(argv[2] != sys.argv[2]))
            subprocess.run([sys.executable, *argv], check=True)
            exit(0)
        buildPlugins(sys.argv[2], sys.argv[3], sexe=int(sys.argv[4]))
    elif sys.argv[1] == "hook":
        if sys.argv[-1] != "0":
            argv = sys.argv.copy()
            argv.append("0")
            argv[0] = absthisfile
            argv[2] = "x86"
            argv.insert(len(argv) - 1, str(int(argv[2] != sys.argv[2])))
            subprocess.run([sys.executable, *argv], check=True)
            argv[2] = "x64"
            argv[4] = str(int(argv[2] != sys.argv[2]))
            subprocess.run([sys.executable, *argv], check=True)
            exit(0)
        buildhook(sys.argv[2], sys.argv[3], hookonly=int(sys.argv[4]))
    elif sys.argv[1] == "pyrt":
        arch = sys.argv[2]
        pythonversion = sys.argv[3]
        target = sys.argv[4]
        py37Path = (
            f"C:\\hostedtoolcache\\windows\\Python\\{pythonversion}\\{arch}\\python.exe"
        )
        os.chdir(rootDir)
        subprocess.run(
            [py37Path, "-m", "pip", "install", "--upgrade", "pip"], check=True
        )
        pyqt_pkg = "PyQt5-winxp" if target == "winxp" else "PyQt5"
        subprocess.run(
            [py37Path, "-m", "pip", "install", "tinycss2", pyqt_pkg], check=True
        )

        # 3.8之后会莫名其妙引用这个b东西，然后这个b东西会把一堆没用的东西导入进来
        shutil.rmtree(os.path.join(os.path.dirname(py37Path), "Lib\\test"))
        shutil.rmtree(os.path.join(os.path.dirname(py37Path), "Lib\\unittest"))
        # 放弃，3.8需要安装KB2533623才能运行，3.7用不着。
        subprocess.run(
            [py37Path, os.path.join(rootthisfiledir, "collectpyruntime.py"), target],
            check=True,
        )
    elif sys.argv[1] == "merge":
        arch = sys.argv[2]
        target = sys.argv[3]
        downloadalls(target)

        os.chdir(rootDir)

        shutil.copytree(
            f"NativeImpl/LunaHook/builds/Release_{target}", "files/LunaHook"
        )
        shutil.copytree(f"NativeImpl/builds/_x64_{target}", "NativeImpl/builds")
        shutil.copytree(f"NativeImpl/builds/_x86_{target}", "NativeImpl/builds")
        for build_arch, exe_name, dll_dir in (
            ("x86", "LunaSubprocess32.exe", "files/DLL32"),
            ("x64", "LunaSubprocess64.exe", "files/DLL64"),
        ):
            os.makedirs(dll_dir)
            src_dir = f"NativeImpl/builds/_{build_arch}_{target}"
            exe_path = os.path.join(src_dir, exe_name)
            if not os.path.exists(exe_path):
                existing = os.listdir(src_dir) if os.path.isdir(src_dir) else []
                raise FileNotFoundError(
                    f"Missing {exe_path}; existing files in {src_dir}: {existing}"
                )
            shutil.copy(exe_path, "files")
            # robocopy returns 0..7 for success; exit codes >= 8 indicate failure
            res = subprocess.run(["robocopy", src_dir, dll_dir, "*.dll"])
            if res.returncode >= 8:
                raise subprocess.CalledProcessError(res.returncode, res.args)

        subprocess.run(
            [sys.executable, os.path.join(rootthisfiledir, "getllamacppinfo.py")],
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                os.path.join(rootthisfiledir, "collectall.py"),
                arch,
                target,
            ],
            check=True,
        )
    elif sys.argv[1] == "exedlls":
        os.makedirs("../collect")
        for _ in (
            "LunaTranslator_x64",
            "LunaTranslator_x64_win7",
            # "LunaTranslator_x86_win7",
            "LunaTranslator_x86_winxp",
        ):
            for __ in myfiles:
                f = os.path.join("../build", _, __)
                if os.path.exists(f):
                    t = os.path.join("../collect", _, __)
                    os.makedirs(os.path.dirname(t))
                    shutil.copy(f, t)
    elif sys.argv[1] == "repack":
        os.makedirs("../signed_exedlls")
        for _dir, _, _fs in os.walk("../signed_exedlls"):
            print(_dir, _fs)
            for _f in _fs:
                f2 = os.path.join(_dir, _f)
                shutil.copy(f2, f2.replace("signed_exedlls", "build"))
        os.makedirs("../signed")
        os.chdir("../build")
        for d in os.listdir("."):
            os.system(
                rf'"C:\Program Files\7-Zip\7z.exe" a -m0=Deflate -mx9 {d}.zip {d}'
            )
            shutil.move(f"{d}.zip", "../signed")
