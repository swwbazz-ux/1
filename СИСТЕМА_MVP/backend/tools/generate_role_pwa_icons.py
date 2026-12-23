"""Сборка значков из общего оригинала role_icons.svg.

Запуск из backend: python tools/generate_role_pwa_icons.py --preview preview.png
Нужны Pillow из requirements.txt и resvg-py==0.5.0 только на машине сборки.
Для Android укажите --android-profiles с путём до mobile/capacitor-shell/profiles.
Отдельный проект планшета указывается через --tablet-profiles.
"""

from __future__ import annotations

import argparse
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image

SOURCE = Path(__file__).with_name('role_icons.svg')
PWA_DIR = SOURCE.parents[1] / 'static' / 'img' / 'pwa'
TABLET = 'mining-master-tablet'
NS = 'http://www.w3.org/2000/svg'
ET.register_namespace('', NS)


def icon_svg(slug: str, *, maskable: bool = False) -> str:
    root = ET.parse(SOURCE).getroot()
    roles = root.find(".//*[@id='roles']")
    symbol = root.find(".//*[@id='symbol']")
    role = roles.find(f"./*[@id='{slug}']")
    if role is None:
        raise ValueError(f'Нет рисунка для {slug}')
    # Вариант для планшета использует ту же каску, что и обычный мастер.
    references = {node.attrib['href'] for node in role.iter(f'{{{NS}}}use')}
    for other in list(roles):
        if other is not role and '#' + other.attrib['id'] not in references:
            roles.remove(other)
    # Внешний контур техники задаёт прозрачность оригиналов диспетчерского
    # пульта. В отдельном SVG оставляем только нужные маски и встраиваем их,
    # чтобы файл открывался и за пределами проекта.
    defs = root.find(f'{{{NS}}}defs')
    masks = {node.get('mask') for node in roles.iter() if node.get('mask')}
    for mask in defs.findall(f'{{{NS}}}mask'):
        if f"url(#{mask.attrib['id']})" not in masks:
            defs.remove(mask)
            continue
        image = mask.find(f'{{{NS}}}image')
        source = SOURCE.parent / image.attrib['href']
        image.set('href', 'data:image/png;base64,' + b64encode(source.read_bytes()).decode('ascii'))
    root.find(f'{{{NS}}}title').text = role.attrib['aria-label']
    symbol.find(f'{{{NS}}}use').set('href', '#' + slug)
    if maskable:
        # Знак помещается в круг диаметром 80%. Фон занимает всю плитку.
        symbol.set('transform', 'translate(48 48) scale(.82) translate(-48 -48)')
    return ET.tostring(root, encoding='unicode')


def render(svg: str) -> Image.Image:
    import resvg_py

    png = resvg_py.svg_to_bytes(svg_string=svg, width=1024, height=1024, skip_system_fonts=True)
    with Image.open(BytesIO(png)) as image:
        if image.convert('RGBA').getchannel('A').getextrema() != (255, 255):
            raise ValueError('У значка приложения должен быть непрозрачный фон')
        return image.convert('RGB')


def export(image: Image.Image, path: Path, size: int) -> None:
    image.resize((size, size), Image.Resampling.LANCZOS).save(path, optimize=True)


def android_icon(profiles: Path, profile: str) -> Path:
    icon = profiles / profile / 'res' / 'drawable-nodpi' / 'app_icon.png'
    if not icon.is_file():
        raise FileNotFoundError(f'Не найден значок профиля {profile} в {profiles}')
    return icon


def save_preview(masters: list[Image.Image], path: Path) -> None:
    columns, tile, gap = 4, 192, 24
    rows = (len(masters) + columns - 1) // columns
    preview = Image.new('RGB', (columns * (tile + gap) + gap, rows * (tile + gap) + gap), '#E8EDF0')
    for index, master in enumerate(masters):
        row, column = divmod(index, columns)
        icon = master.resize((tile, tile), Image.Resampling.LANCZOS)
        preview.paste(icon, (gap + column * (tile + gap), gap + row * (tile + gap)))
    path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(path)


def main() -> None:
    parser = argparse.ArgumentParser(description='Собрать значки приложений Коппер Рисорсез')
    parser.add_argument('--output-dir', type=Path, default=PWA_DIR)
    parser.add_argument('--android-profiles', type=Path)
    parser.add_argument('--tablet-profiles', type=Path)
    parser.add_argument('--svg-dir', type=Path)
    parser.add_argument('--preview', type=Path)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.svg_dir:
        args.svg_dir.mkdir(parents=True, exist_ok=True)
    masters = []
    for role in ET.parse(SOURCE).getroot().find(".//*[@id='roles']"):
        slug = role.attrib['id']
        svg = icon_svg(slug)
        if args.svg_dir:
            (args.svg_dir / f'{slug}.svg').write_text(svg, encoding='utf-8')
        master = render(svg)
        if args.preview:
            masters.append(master)
        if slug == TABLET:
            if args.tablet_profiles:
                target = android_icon(args.tablet_profiles, 'mining_master_tablet')
                export(render(icon_svg(slug, maskable=True)), target, 512)
            continue
        for size in (180, 192, 512):
            export(master, args.output_dir / f'{slug}-{size}.png', size)
        masked = args.output_dir / f'{slug}-maskable-512.png'
        export(render(icon_svg(slug, maskable=True)), masked, 512)
        if args.android_profiles and slug in ('driver', 'excavator'):
            android_icon(args.android_profiles, slug).write_bytes(masked.read_bytes())
    if args.preview:
        save_preview(masters, args.preview)


if __name__ == '__main__':
    main()
