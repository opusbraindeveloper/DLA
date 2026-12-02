"""Prepare the static DLA website for local review."""
from pathlib import Path
import shutil


HERE = Path(__file__).resolve().parent
BRAND = HERE.parent / 'drive_downloader/static/brand.svg'


def main():
    output = HERE / 'dist'
    output.mkdir(exist_ok=True)
    for name in ('index.html', 'en.html', 'style.css'):
        shutil.copyfile(HERE / 'src' / name, output / name)
    shutil.copyfile(BRAND, output / 'brand.svg')
    print(output / 'index.html')


if __name__ == '__main__':
    main()
