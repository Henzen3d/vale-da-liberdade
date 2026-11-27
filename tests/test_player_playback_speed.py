from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse
import wave

from playwright.sync_api import sync_playwright


PUBLIC = Path(__file__).resolve().parents[1] / "public"


def test_episode_speed_survives_track_changes_and_reload():
    episodes = [
        dict(id=f"ep-{n}", title=f"Edicao {n}", date=f"2026-11-0{n}",
             type="diario", audio_url=f"/audio/{n}.wav")
        for n in (4, 3, 2, 1)
    ]
    audio = BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(2 * 8000 * 2))

    def serve(route):
        url = urlparse(route.request.url)
        if url.hostname != "player.test":
            return route.abort()
        if url.path == "/data/episodes.json":
            return route.fulfill(json={"episodes": episodes})
        if url.path.endswith(".wav"):
            return route.fulfill(body=audio.getvalue(), content_type="audio/wav")
        path = PUBLIC / (url.path.lstrip("/") or "index.html")
        if path.is_file():
            return route.fulfill(path=path)
        route.fulfill(status=404)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(service_workers="block")
        page.route("**/*", serve)
        page.goto("http://player.test/")
        pill = page.locator("#fullSpeedPill")

        def click(selector):
            page.locator(selector).first.evaluate("(button) => button.click()")

        def expect_playing(episode_id, rate):
            page.wait_for_function(
                """([id, rate]) => {
                    const state = PlayerManager.getAudioState();
                    return state.episode?.id === id && !audioEl.paused
                        && audioEl.readyState >= 2 && audioEl.playbackRate === rate;
                }""", arg=[episode_id, rate], timeout=5000,
            )
            assert pill.text_content() == f"{rate}x"

        click('[data-play="ep-3"]')
        click("#fullSpeedPill")
        expect_playing("ep-3", 1.25)
        click('[data-play="ep-2"]')
        expect_playing("ep-2", 1.25)
        # Let the short audio end naturally to exercise autoplay.
        expect_playing("ep-1", 1.25)

        page.reload()
        assert pill.text_content() == "1.25x"
        click('[data-play="ep-3"]')
        expect_playing("ep-3", 1.25)
        click("#fullSpeedPill")
        expect_playing("ep-3", 1.5)
        browser.close()
