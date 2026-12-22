import compileall
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run_step(label, command):
    print(f'==> {label}')
    completed = subprocess.run(command, cwd=ROOT)
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)


def main():
    print('==> Compiling application code')
    if not compileall.compile_dir(str(ROOT / 'app'), quiet=1):
        raise SystemExit(1)
    if (ROOT / 'tests').exists() and not compileall.compile_dir(str(ROOT / 'tests'), quiet=1):
        raise SystemExit(1)
    if not compileall.compile_file(str(ROOT / 'config.py'), quiet=1):
        raise SystemExit(1)
    if not compileall.compile_file(str(ROOT / 'run.py'), quiet=1):
        raise SystemExit(1)
    if not compileall.compile_dir(str(ROOT / 'scripts'), quiet=1):
        raise SystemExit(1)

    run_step('Running smoke tests', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py'])
    print('Verification completed successfully.')


if __name__ == '__main__':
    main()
