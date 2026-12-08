"""O processo filho que decodifica a capa de uma faixa (skins de imagem). Não é importado por ninguém: ``covers.py`` o abre
com ``python -I``, sem ambiente (``env={}``), em ``/`` e com a saída de erro descartada.

Roda dentro do sandbox dos decodificadores (``utils/sandbox.py``), com limites de memória, CPU, arquivos, processos e core, tudo
ANTES de ler a entrada e de importar o Pillow; sem o sandbox, sai sem decodificar. Lê o corpo na entrada padrão (até 2 MiB)
e o formato já detectado pelo pai no argumento (só JPEG, PNG e WEBP); devolve na saída padrão exatamente 240 × 240 pixels RGB
crus (172.800 bytes), com o recorte central e a redução já feitos. O pai nunca roda decodificador sobre bytes de fora.

- o Pillow abre SÓ o formato detectado (``formats=``);
- ``MAX_IMAGE_PIXELS`` (2048²) conferido antes e depois do ``load()``; aviso de bomba vira erro;
- sem tolerância a arquivo truncado; limites de texto do PNG; só o quadro 0; JPEG reduzido já na decodificação (``draft``);
- sem perfil ICC e sem ``exif_transpose`` (capa girada é aceitável; EXIF é superfície de parse);
- alfa (RGBA, LA, paleta com ``tRNS``) composto sobre ``#8B5CF6``, nunca descartado para preto;
- tarja escura das bordas cortada antes do recorte central: linha ou coluna com luminância ≤ 16 em ≥ 98 % dos pixels, até 25 % por lado.

Qualquer defeito é saída com código diferente de zero e nada na saída: o pai trata como "sem capa".
"""

import resource
import sys
from pathlib import Path

# o módulo do sandbox pelo caminho do próprio pacote (``-I`` não põe nada no ``sys.path``); só stdlib, antes de qualquer outra coisa.
# No fim do ``sys.path``: a biblioteca padrão e o ``site-packages`` continuam na frente.
sys.path.append(str(Path(__file__).resolve().parents[3]))
from empiremuse.utils.sandbox import enter_sandbox  # noqa: E402

MAX_INPUT = 2 * 1024 * 1024
MAX_PIXELS = 2048 * 2048
SIDE = 240
ADDRESS_SPACE = 768 * 1024 * 1024
CPU_SECONDS = 3
FORMATS = ("JPEG", "PNG", "WEBP")
BACKDROP = (0x8B, 0x5C, 0xF6, 255)  # o violeta Nebulosa por baixo do alfa
DARK_LUMA = 16
# a média BOX de uma linha da máscara (255 = escuro) em 0..255: 250 é o primeiro inteiro ≥ 98 % (249,9)
DARK_SHARE = 250
MAX_TRIM_SHARE = 0.25


def _limit() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # não grava arquivo (a saída padrão é um pipe)
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))  # não abre processo nem thread


def _flatten(image_module, image):
    """RGB sem alfa: o que tem transparência (RGBA, LA, paleta ou cinza com ``tRNS``) é composto sobre ``BACKDROP``."""
    if not image.has_transparency_data:
        return image.convert("RGB")
    rgba = image.convert("RGBA")  # paleta ou cinza com tRNS: o Pillow só converte sem aviso passando por RGBA
    backdrop = image_module.new("RGBA", rgba.size, BACKDROP)
    backdrop.alpha_composite(rgba)
    return backdrop.convert("RGB")


def _dark_lines(image_module, mask, count: int, *, rows: bool) -> list[bool]:
    """Para cada linha (ou coluna) da máscara, se ≥ 98 % dos pixels são escuros (média BOX em C, sem laço por pixel)."""
    size = (1, count) if rows else (count, 1)
    means = mask.resize(size, image_module.Resampling.BOX).tobytes()
    return [value >= DARK_SHARE for value in means]


def _edge(dark: list[bool], limit: int) -> int:
    """Quantas linhas escuras seguidas a partir da borda, até ``limit``."""
    count = 0
    while count < limit and dark[count]:
        count += 1
    return count


def _trim_box(image_module, rgb) -> tuple[int, int, int, int]:
    """A caixa sem a tarja escura das bordas (até 25 % de cada lado)."""
    width, height = rgb.size
    mask = rgb.convert("L").point(lambda value: 255 if value <= DARK_LUMA else 0)
    rows = _dark_lines(image_module, mask, height, rows=True)
    cols = _dark_lines(image_module, mask, width, rows=False)
    max_rows, max_cols = int(height * MAX_TRIM_SHARE), int(width * MAX_TRIM_SHARE)
    top, bottom = _edge(rows, max_rows), _edge(rows[::-1], max_rows)
    left, right = _edge(cols, max_cols), _edge(cols[::-1], max_cols)
    return left, top, width - right, height - bottom


def main() -> int:
    enter_sandbox()  # primeiro de tudo; sem sandbox o processo sai aqui
    _limit()  # antes de importar o Pillow (o decodificador é a parte arriscada)
    if len(sys.argv) != 2 or sys.argv[1] not in FORMATS:
        return 2
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    if not data or len(data) > MAX_INPUT:
        return 3

    import io
    import warnings

    from PIL import Image, ImageFile, PngImagePlugin

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    PngImagePlugin.MAX_TEXT_CHUNK = 4096
    PngImagePlugin.MAX_TEXT_MEMORY = 16384
    warnings.simplefilter("error")  # a "bomba" entre 1x e 2x o limite é só um aviso no Pillow: aqui vira erro

    with Image.open(io.BytesIO(data), formats=[sys.argv[1]]) as image:
        width, height = image.size
        if width < 1 or height < 1 or width * height > MAX_PIXELS:
            return 4
        image.seek(0)  # só o quadro 0
        # JPEG (e MPO) decodifica já reduzido (1/2, 1/4 ou 1/8, nunca abaixo do alvo); nos outros formatos não faz nada
        image.draft("RGB", (SIDE, SIDE))
        image.load()
        width, height = image.size
        if width < 1 or height < 1 or width * height > MAX_PIXELS:
            return 4
        rgb = _flatten(Image, image)
    left, top, right, bottom = _trim_box(Image, rgb)
    width, height = right - left, bottom - top
    side = min(width, height)
    left, top = left + (width - side) // 2, top + (height - side) // 2
    square = rgb.crop((left, top, left + side, top + side)).resize((SIDE, SIDE), Image.Resampling.LANCZOS)
    pixels = square.tobytes()
    if len(pixels) != SIDE * SIDE * 3:
        return 5
    sys.stdout.buffer.write(pixels)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException:  # noqa: BLE001 - qualquer coisa (memória, bomba, formato quebrado) é "sem capa"; nada vai para a saída de erro
        code = 1
    sys.exit(code)
