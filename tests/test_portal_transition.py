"""Testes de validação da animação suave de zoom out/in ao mudar de portal no browser mockup e SFX de transição (whoosh)."""
import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
MOCKUP_DIR = ROOT / "references" / "youtube" / "mockup-browser"


@pytest.mark.parametrize("filename", ["mockup-browser.html", "mockup-brower.html"])
def test_portal_swap_is_dry_cut(filename):
    """Troca de portal no mesmo mockup é corte seco. Troca de tipo continua no mockup."""
    path = MOCKUP_DIR / filename
    assert path.is_file(), f"{filename} deve existir"
    content = path.read_text(encoding="utf-8")

    assert "_animatePortalTransition" in content
    assert "corte seco" in content
    assert "duration: 0.28" not in content
    assert "transitionToX" in content
    assert "transitionToBrowser" in content
    assert "highlightOverlay.hidden = true" in content


def test_transition_sfx_assets_exist():
    """Garante que os arquivos de SFX whoosh existem tanto no mockup quanto em branding."""
    mockup_sfx_dir = MOCKUP_DIR / "assets" / "sfx"
    branding_sfx_dir = ROOT / "branding" / "audio" / "sfx"

    for d in (mockup_sfx_dir, branding_sfx_dir):
        wav = d / "whoosh.wav"
        mp3 = d / "whoosh.mp3"
        assert wav.is_file(), f"{wav} deve existir"
        assert mp3.is_file(), f"{mp3} deve existir"
        assert wav.stat().st_size > 1000, f"{wav} não deve ser vazio"
        assert mp3.stat().st_size > 1000, f"{mp3} não deve ser vazio"


def test_find_whoosh_sfx_helper():
    """Valida a resolução do SFX whoosh no módulo de render."""
    from scripts.bm_video.render import find_whoosh_sfx
    sfx = find_whoosh_sfx()
    assert sfx is not None, "find_whoosh_sfx deve localizar o arquivo de áudio"
    assert sfx.is_file()


def test_find_portal_transition_times():
    """Valida identificação de momentos de troca de portal a partir de timeline_beats."""
    from scripts.bm_video.render import find_portal_transition_times

    beats = [
        {"kind": "source", "t0": 0.0, "t1": 10.0, "shot": "shot_01.png", "url": "https://g1.com", "titulo": "A"},
        {"kind": "source", "t0": 10.0, "t1": 15.0, "shot": "shot_01.png", "url": "https://g1.com", "titulo": "A", "visual_variant": "portal_zoom"},
        {"kind": "source", "t0": 15.0, "t1": 25.0, "shot": "shot_02.png", "url": "https://folha.com", "titulo": "B"},
        {"kind": "quote", "t0": 25.0, "t1": 30.0, "visual_payload": {"quote": "X"}},
        {"kind": "source", "t0": 30.0, "t1": 40.0, "shot": "shot_03.png", "url": "https://poder360.com", "titulo": "C"},
    ]
    times = find_portal_transition_times(beats)
    # Deve detectar t0=15.0 (mudança de shot_01 para shot_02) e t0=30.0 (mudança para shot_03)
    assert 15.0 in times
    assert 30.0 in times
    assert 0.0 not in times  # Frame zero ignorado


def test_mix_portal_transition_sfx(tmp_path):
    """Valida a mixagem do SFX whoosh em um áudio existente via ffmpeg."""
    import subprocess
    from scripts.bm_video.render import mix_portal_transition_sfx

    dummy_audio = tmp_path / "voice.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=f=440:r=48000:d=4", "-c:a", "pcm_s16le", str(dummy_audio)],
        check=True, capture_output=True,
    )
    mixed = mix_portal_transition_sfx(dummy_audio, [1.5], tmp_path, vol=0.18)
    assert mixed.is_file(), "Arquivo mixado com SFX deve ser gerado"
    assert mixed.stat().st_size > 10000


def test_portal_transition_playwright_runtime():
    """Testa no runtime do Playwright o corte seco entre portais, sub-beats e troca de tipos de mockup."""
    from functools import partial
    from playwright.sync_api import sync_playwright
    import http.server
    import socketserver
    import threading
    import urllib.parse

    def _svg_data_url(label: str, bg: str) -> str:
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800">'
            f'<rect width="100%" height="100%" fill="{bg}"/>'
            f'<text x="60" y="120" font-size="64" fill="#ffffff">{label}</text>'
            f"</svg>"
        )
        return "data:image/svg+xml;charset=utf-8," + urllib.parse.quote(svg)

    img_portal_1 = _svg_data_url("G1 Politica", "#1e3a8a")
    img_portal_2 = _svg_data_url("Folha Poder", "#991b1b")
    img_portal_3 = _svg_data_url("Poder360 Economia", "#065f46")

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    handler = partial(QuietHandler, directory=str(ROOT))
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as httpd:
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1920, "height": 1080})

                page.goto(
                    f"http://127.0.0.1:{port}/references/youtube/mockup-browser/mockup-browser.html",
                    wait_until="domcontentloaded",
                )
                page.wait_for_function("() => !!window.VDL_MOCKUP")

                # 1. Frame zero: carga estática (aguardando fim da animação inicial browserEntrance)
                res_init = page.evaluate(
                    """async (img) => {
                        window.VDL_MOCKUP.update({
                            url: "https://g1.globo.com/politica",
                            titulo: "Matéria Inicial",
                            pageImage: img
                        });
                        const browserEl = document.getElementById("browserMockup");
                        await Promise.all(browserEl.getAnimations().map((a) => a.finished));
                        const pageShot = document.getElementById("pageShot");
                        const urlEl = document.getElementById("urlText");
                        const tabEl = document.getElementById("tabTitle");
                        const cs = getComputedStyle(browserEl);
                        return {
                            hasRendered: window.VDL_MOCKUP._hasRenderedFirstPortal,
                            hasZoomTween: !!window.VDL_MOCKUP._portalZoomTween,
                            display: cs.display,
                            visibility: cs.visibility,
                            opacity: cs.opacity,
                            transform: cs.transform,
                            src: pageShot ? pageShot.getAttribute("src") : "",
                            urlText: urlEl ? urlEl.textContent : "",
                            tabTitle: tabEl ? tabEl.textContent : ""
                        };
                    }""",
                    img_portal_1,
                )
                assert res_init["hasRendered"] is True
                assert res_init["hasZoomTween"] is False
                assert res_init["display"] == "flex"
                assert res_init["visibility"] == "visible"
                assert res_init["src"] == img_portal_1
                assert "g1.globo.com" in res_init["urlText"]
                assert "Matéria Inicial" in res_init["tabTitle"]

                # 2. Mudança de portal: corte seco imediato na próxima atualização visual, sem zoom residual
                res_change = page.evaluate(
                    """(img) => new Promise((resolve) => {
                        window.VDL_MOCKUP.update({
                            url: "https://folha.uol.com.br/poder",
                            titulo: "Nova Matéria de Outro Portal",
                            pageImage: img
                        });
                        requestAnimationFrame(() => {
                            requestAnimationFrame(() => {
                                const browserEl = document.getElementById("browserMockup");
                                const pageShot = document.getElementById("pageShot");
                                const urlEl = document.getElementById("urlText");
                                const tabEl = document.getElementById("tabTitle");
                                const cs = getComputedStyle(browserEl);
                                resolve({
                                    hasZoomTween: !!window.VDL_MOCKUP._portalZoomTween,
                                    display: cs.display,
                                    visibility: cs.visibility,
                                    opacity: cs.opacity,
                                    inlineTransform: browserEl.style.transform,
                                    computedTransform: cs.transform,
                                    src: pageShot ? pageShot.getAttribute("src") : "",
                                    urlText: urlEl ? urlEl.textContent : "",
                                    tabTitle: tabEl ? tabEl.textContent : ""
                                });
                            });
                        });
                    })""",
                    img_portal_2,
                )
                assert res_change["hasZoomTween"] is False
                assert res_change["src"] == img_portal_2
                assert "folha.uol.com.br" in res_change["urlText"]
                assert "Nova Matéria" in res_change["tabTitle"]
                assert res_change["display"] == "flex"
                assert res_change["visibility"] == "visible"
                assert res_change["opacity"] == "1"
                assert res_change["inlineTransform"] == "none"
                assert res_change["computedTransform"] in ("none", "matrix(1, 0, 0, 1, 0, 0)")

                # 3. Sub-beat na mesma matéria: preserva janela visível e sem zoom
                res_subbeat = page.evaluate(
                    """(img) => {
                        window.VDL_MOCKUP.update({
                            url: "https://folha.uol.com.br/poder",
                            titulo: "Nova Matéria de Outro Portal",
                            pageImage: img,
                            visual_variant: "portal_zoom"
                        });
                        const browserEl = document.getElementById("browserMockup");
                        const pageShot = document.getElementById("pageShot");
                        const cs = getComputedStyle(browserEl);
                        return {
                            hasZoomTween: !!window.VDL_MOCKUP._portalZoomTween,
                            src: pageShot ? pageShot.getAttribute("src") : "",
                            display: cs.display,
                            visibility: cs.visibility
                        };
                    }""",
                    img_portal_2,
                )
                assert res_subbeat["hasZoomTween"] is False
                assert res_subbeat["src"] == img_portal_2
                assert res_subbeat["display"] == "flex"
                assert res_subbeat["visibility"] == "visible"

                # 4. Transições entre tipos de mockup: browser -> quote -> browser
                res_quote = page.evaluate(
                    """() => {
                        window.VDL_MOCKUP.update({
                            kind: "quote",
                            visual_component: "quote",
                            quote: "Declaração decisiva no plenário.",
                            autor: "Relator Teste"
                        });
                        const stageEl = document.getElementById("broadcastStage");
                        const quoteCard = document.getElementById("quoteCard");
                        const stageCs = getComputedStyle(stageEl);
                        const cardCs = getComputedStyle(quoteCard);
                        return {
                            mode: window.VDL_MOCKUP.currentMode,
                            stageDisplay: stageCs.display,
                            quoteDisplay: cardCs.display
                        };
                    }"""
                )
                assert res_quote["mode"] == "quote"
                assert res_quote["stageDisplay"] == "flex"
                assert res_quote["quoteDisplay"] == "flex"

                res_back = page.evaluate(
                    """(img) => {
                        window.VDL_MOCKUP.update({
                            kind: "source",
                            visual_component: "source",
                            url: "https://poder360.com.br/economia",
                            titulo: "Matéria Poder360",
                            pageImage: img
                        });
                        const browserEl = document.getElementById("browserMockup");
                        const urlEl = document.getElementById("urlText");
                        const cs = getComputedStyle(browserEl);
                        return {
                            mode: window.VDL_MOCKUP.currentMode,
                            browserDisplay: cs.display,
                            browserVisibility: cs.visibility,
                            urlText: urlEl ? urlEl.textContent : ""
                        };
                    }""",
                    img_portal_3,
                )
                assert res_back["mode"] == "browser"
                assert res_back["browserDisplay"] == "flex"
                assert res_back["browserVisibility"] == "visible"
                assert "poder360.com.br" in res_back["urlText"]

                browser.close()
        finally:
            httpd.shutdown()
