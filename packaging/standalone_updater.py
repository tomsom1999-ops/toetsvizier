"""Small Windows updater; bundled with payload.zip by build_patch_exe.py."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from queue import Empty, SimpleQueue
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile


def file_progress(report, stage, done, total):
    if report is not None and (done in (0, total) or done % 25 == 0):
        report(stage, done, total)


def inspect_package(package, report=None):
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        files = manifest['files']
        hashes = manifest['sha256']
        if not files or len({name.casefold() for name in files}) != len(files):
            raise ValueError('Ongeldige bestandslijst.')
        if sorted(archive.namelist()) != sorted(['manifest.json', *files]):
            raise ValueError('De inhoud wijkt af van de bestandslijst.')
        file_progress(report, 'Updatepakket controleren', 0, len(files))
        for index, name in enumerate(files, 1):
            path = PureWindowsPath(name)
            if (path.is_absolute() or path.drive or '..' in path.parts or ':' in name
                    or any(part.casefold() in {'data', 'backups', 'config', 'exports', 'logs'} for part in path.parts)
                    or path.suffix.casefold() in {'.db', '.sqlite', '.sqlite3', '.tviz'}):
                raise ValueError(f'Beschermd of ongeldig pad: {name}')
            digest = hashlib.sha256(archive.read(name)).hexdigest()
            if digest.casefold() != hashes[name].casefold():
                raise ValueError(f'Bestand beschadigd: {name}')
            file_progress(report, 'Updatepakket controleren', index, len(files))
        return manifest


def find_installation():
    candidates = []
    if sys.platform == 'win32':
        import winreg
        key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\{E55D8EE5-4370-4C66-B0AF-1489A3B6169E}_is1'
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    candidates.append(Path(winreg.QueryValueEx(handle, 'InstallLocation')[0]))
            except OSError:
                pass
    candidates.append(Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'ToetsVizier')
    return next((path for path in candidates if (path / 'ToetsVizier.exe').is_file()), None)


def apply_patch(package, root, backup, report=None):
    manifest = inspect_package(package, report)
    root = Path(root).resolve()
    if not (root / 'ToetsVizier.exe').is_file():
        raise ValueError('Kies de bestaande ToetsVizier-installatiemap.')
    files = manifest['files']
    # Refuse junctions/symlinks leading outside the installation.
    for name in files:
        (root / name).resolve().relative_to(root)
    for name, expected in manifest.get('baseline_sha256', {}).items():
        target = (root / name).resolve()
        target.relative_to(root)
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest().casefold() != expected.casefold():
            raise ValueError('Deze patch past niet bij de geïnstalleerde programmaversie. Gebruik een passend updatepakket.')
    backup = Path(backup)
    backup.mkdir(parents=True, exist_ok=False)
    existing = set()
    file_progress(report, 'Back-up maken', 0, len(files))
    for index, name in enumerate(files, 1):
        target = root / name
        if target.exists():
            saved = backup / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, saved)
            existing.add(name)
        file_progress(report, 'Back-up maken', index, len(files))

    # Replace the executable first. If Windows has it locked, the runtime
    # stays intact. A failed atomic replacement never touches its target.
    ordered_files = sorted(files, key=lambda name: name.casefold() != 'toetsvizier.exe')
    touched = []
    with tempfile.TemporaryDirectory(prefix='.toetsvizier-update-', dir=root) as directory:
        staged = Path(directory) / 'replacement'
        try:
            with zipfile.ZipFile(package) as archive:
                file_progress(report, 'Update installeren', 0, len(files))
                for index, name in enumerate(ordered_files, 1):
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(name) as source, staged.open('wb') as destination:
                        shutil.copyfileobj(source, destination)
                    if hashlib.sha256(staged.read_bytes()).hexdigest().casefold() != manifest['sha256'][name].casefold():
                        raise ValueError(f'Controle na kopiëren mislukt: {name}')
                    os.replace(staged, target)
                    touched.append(name)
                    file_progress(report, 'Update installeren', index, len(files))
        except Exception as error:
            failed = []
            file_progress(report, 'Vorige installatie herstellen', 0, len(touched))
            for index, name in enumerate(reversed(touched), 1):
                target = root / name
                try:
                    if name in existing:
                        shutil.copy2(backup / name, staged)
                        os.replace(staged, target)
                    else:
                        target.unlink(missing_ok=True)
                except OSError:
                    failed.append(name)
                file_progress(report, 'Vorige installatie herstellen', index, len(touched))
            if failed:
                raise RuntimeError(f'Update en herstel mislukt. Back-up: {backup}. Bestanden: {", ".join(failed)}') from error
            raise RuntimeError(f'Update mislukt; vorige bestanden hersteld. {error}') from error
    return manifest


def cleanup_update_backups(backup: Path) -> bool:
    # Keep the new backup and the newest other backup, including the legacy layout.
    directory = backup.parent
    try:
        if directory.is_symlink() or directory.is_junction():
            return False
        previous = [
            entry for entry in directory.iterdir()
            if entry != backup and entry.is_dir()
            and not entry.is_symlink() and not entry.is_junction()
            and (
                re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9]{6}', entry.name)
                or (
                    re.fullmatch(r'voor-updatepakket-[0-9]{8}-[0-9]{6}', entry.name)
                    and (entry / 'manifest.json').is_file()
                    and (entry / 'files').is_dir()
                )
            )
        ]
    except OSError:
        return False

    previous.sort(key=lambda entry: entry.name.removeprefix('voor-updatepakket-'), reverse=True)
    complete = True
    for entry in previous[1:]:
        try:
            shutil.rmtree(entry)
        except OSError:
            complete = False
    return complete


def installation_windows(executable):
    if sys.platform != 'win32':
        return {}
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    user = ctypes.WinDLL('user32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetWindow.restype = wintypes.HWND
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]

    executable = executable.resolve()
    matches = {}

    @callback_type
    def visit(window, _):
        if not user.IsWindowVisible(window) or user.GetWindow(window, 4):  # GW_OWNER
            return True
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        process = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if process:
            try:
                image = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(image))
                if (kernel.QueryFullProcessImageNameW(process, 0, image, ctypes.byref(size))
                        and Path(image.value) == executable):
                    matches.setdefault(pid.value, []).append(window)
            finally:
                kernel.CloseHandle(process)
        return True

    if not user.EnumWindows(visit, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return matches


def wait_for_shutdown(report, pids, windows=()):
    if not pids:
        return
    import ctypes
    from ctypes import wintypes
    from contextlib import ExitStack
    import time

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    report('ToetsVizier afsluiten', None, None, 'Rond eventuele opslagvragen af in ToetsVizier.')
    with ExitStack() as stack:
        processes = {}
        for pid in pids:
            process = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
            if process:
                stack.callback(kernel.CloseHandle, process)
                processes[pid] = process
            elif ctypes.get_last_error() != 87:  # ERROR_INVALID_PARAMETER: process already exited
                raise RuntimeError('Kan niet controleren of ToetsVizier is afgesloten.')

        for pid, hwnds in windows:
            if pid in processes:
                for hwnd in hwnds:
                    if not user.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
                        raise RuntimeError('Automatisch afsluiten is niet gelukt. Sluit ToetsVizier en probeer opnieuw.')

        deadline = time.monotonic() + 120
        while processes:
            for pid, process in list(processes.items()):
                result = kernel.WaitForSingleObject(process, 0)
                if result == 0:
                    del processes[pid]
                elif result != 258:  # WAIT_TIMEOUT
                    raise RuntimeError('Afsluiten van ToetsVizier kon niet worden bevestigd.')
            if processes:
                if time.monotonic() >= deadline:
                    raise RuntimeError('ToetsVizier is nog geopend. Rond je werk af en probeer opnieuw.')
                time.sleep(0.1)


class UpdateWindow:
    def __init__(self, window):
        import tkinter as tk
        from tkinter import ttk

        self.window = window
        self.choice = tk.StringVar(master=window)
        self.progress_running = False
        window.title('ToetsVizier bijwerken')
        window.configure(background='#f4f7fb')
        window.minsize(510, 355)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)

        style = ttk.Style(window)
        style.theme_use('clam')
        style.configure('Update.TButton', font=('Segoe UI', 10), padding=(16, 8))
        style.configure('Primary.Update.TButton', foreground='white', background='#1d4ed8',
                        bordercolor='#1d4ed8', focuscolor='white')
        style.map('Primary.Update.TButton', background=[('pressed', '#1e3a8a'), ('active', '#1e40af')])
        style.configure('Update.Horizontal.TProgressbar', background='#2563eb',
                        troughcolor='#e5edf8', bordercolor='#e5edf8', thickness=8)

        header = tk.Frame(window, background='#10264a', padx=26, pady=17)
        header.grid(row=0, column=0, sticky='ew')
        self.title = tk.Label(header, text='ToetsVizier bijwerken', background='#10264a',
                              foreground='white', font=('Segoe UI', 19, 'bold'), anchor='w')
        self.title.pack(fill='x')

        body = tk.Frame(window, background='white', padx=20, pady=17,
                        highlightthickness=1, highlightbackground='#dbe5f1')
        body.grid(row=1, column=0, sticky='nsew', padx=22, pady=(18, 8))
        self.heading = tk.Label(body, background='white', foreground='#10264a',
                                anchor='w', font=('Segoe UI', 13, 'bold'))
        self.heading.pack(fill='x')
        self.detail = tk.Label(body, background='white', foreground='#334155',
                               anchor='w', justify='left', wraplength=415, font=('Segoe UI', 10))
        self.detail.pack(fill='x', pady=(7, 0))
        self.progress = ttk.Progressbar(body, style='Update.Horizontal.TProgressbar')
        self.detail.bind('<Configure>', lambda event: self.detail.configure(wraplength=event.width))

        self.actions = tk.Frame(window, background='#f4f7fb')
        self.actions.grid(row=2, column=0, sticky='ew', padx=22, pady=(4, 17))
        self.cancel = ttk.Button(self.actions, style='Update.TButton',
                                 command=lambda: self.choice.set('cancel'))
        self.primary = ttk.Button(self.actions, style='Primary.Update.TButton',
                                  command=lambda: self.choice.set('continue'))
        self.busy()

    def busy(self):
        for button in (self.primary, self.cancel):
            button.pack_forget()
        self.window.protocol('WM_DELETE_WINDOW', lambda: None)

    def show(self, heading, detail):
        if self.progress_running:
            self.progress.stop()
            self.progress_running = False
        self.progress.pack_forget()
        self.heading.configure(text=heading, foreground='#10264a')
        self.detail.configure(text=detail)

    def show_progress(self, heading, done=None, total=None, detail=''):
        self.heading.configure(text=heading, foreground='#10264a')
        if total is not None:
            if self.progress_running:
                self.progress.stop()
                self.progress_running = False
            self.progress.configure(mode='determinate', maximum=max(total, 1), value=done)
            self.detail.configure(text=f'{done:,} van {total:,} bestanden'.replace(',', '.'))
        else:
            if not self.progress_running:
                self.progress.configure(mode='indeterminate')
                self.progress.start(16)
                self.progress_running = True
            self.detail.configure(text=detail)
        if not self.progress.winfo_manager():
            self.progress.pack(fill='x', pady=(15, 0))

    def ask(self, heading, detail, action, cancel='Annuleren'):
        self.show(heading, detail)
        self.choice.set('')
        self.window.protocol('WM_DELETE_WINDOW', lambda: self.choice.set('cancel'))
        if action:
            self.primary.configure(text=action)
            self.primary.pack(side='right')
        self.cancel.configure(text=cancel)
        self.cancel.pack(side='right', padx=(0, 9) if action else (0, 0))
        (self.primary if action else self.cancel).focus_set()
        self.window.wait_variable(self.choice)
        self.busy()
        return self.choice.get() == 'continue'


def run_update_task(window, show_progress, task):
    import tkinter as tk

    messages = SimpleQueue()
    finished = tk.BooleanVar(master=window, value=False)
    with ThreadPoolExecutor(max_workers=1) as executor:
        def report(*message):
            messages.put(message)

        future = executor.submit(task, report)

        def poll():
            try:
                while True:
                    show_progress(*messages.get_nowait())
            except Empty:
                pass
            if future.done():
                finished.set(True)
            else:
                window.after(100, poll)

        window.after(0, poll)
        window.wait_variable(finished)
        return future.result()


def main():
    import argparse
    import tkinter as tk
    from tkinter import filedialog
    from datetime import datetime
    parser = argparse.ArgumentParser()
    parser.add_argument('--package', type=Path)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--wait-pid', type=int, default=0)
    parser.add_argument('--check', action='store_true', help='Controleer het pakket zonder bestanden te wijzigen.')
    args = parser.parse_args()
    if args.check:
        package = args.package or Path(getattr(sys, '_MEIPASS', Path(__file__).parent)) / 'payload.zip'
        inspect_package(package)
        return
    window = tk.Tk()
    view = UpdateWindow(window)
    package = args.package or Path(getattr(sys, '_MEIPASS', Path(__file__).parent)) / 'payload.zip'
    try:
        view.show_progress('Updatepakket openen')
        manifest = run_update_task(window, view.show_progress, lambda report: inspect_package(package, report))
        version = manifest['version']
        view.title.configure(text=f'ToetsVizier {version}')
        root = args.root or find_installation()
        if root is None:
            selected = filedialog.askdirectory(parent=window, title='Kies de bestaande ToetsVizier-installatiemap')
            if not selected:
                return
            root = Path(selected)
        icon = root / 'ToetsVizier.ico'
        if sys.platform == 'win32' and icon.is_file():
            try:
                window.iconbitmap(str(icon))
            except tk.TclError:
                pass
        if args.wait_pid:
            run_update_task(window, view.show_progress, lambda report: wait_for_shutdown(report, (args.wait_pid,)))
        else:
            windows = installation_windows(root / 'ToetsVizier.exe')
            if windows:
                if not view.ask(
                    'ToetsVizier is nog open',
                    'Sla je werk op. Openstaande opslagvragen verschijnen in ToetsVizier. '
                    'De update start na je volgende bevestiging.',
                    'ToetsVizier afsluiten',
                ):
                    return
                run_update_task(
                    window, view.show_progress,
                    lambda report: wait_for_shutdown(report, windows, windows.items()),
                )
            if not view.ask(
                'Klaar om te installeren',
                f'Installatiemap: {root}\n\nJe vakbestanden, resultaten en instellingen blijven bewaard.',
                'Update installeren',
            ):
                return
        backup = Path(os.environ.get('LOCALAPPDATA', tempfile.gettempdir())) / 'ToetsVizier' / 'backups' / 'updates' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')

        def install(report):
            apply_patch(package, root, backup, report)
            report('Oudere updateback-ups opruimen')
            return cleanup_update_backups(backup)

        cleaned_up = run_update_task(window, view.show_progress, install)
        detail = f'Je kunt weer verder in ToetsVizier.\n\nProgrammaback-up: {backup}'
        if not cleaned_up:
            detail += '\nSommige oudere updateback-ups konden niet worden opgeruimd.'
        if view.ask('Update voltooid', detail, 'ToetsVizier starten', cancel='Sluiten'):
            subprocess.Popen(
                [str(root / 'ToetsVizier.exe')], cwd=root,
                env={**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT': '1'},
            )
    except Exception as error:
        view.ask('Update niet voltooid', str(error), None, cancel='Sluiten')
    finally:
        window.destroy()


if __name__ == '__main__':
    main()
