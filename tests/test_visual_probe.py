"""Live headless Chrome/Chromium CDP integration tests for visual_probe."""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from gh_agent_orch.visual_probe import _find_browser, run_visual_probe


_GOOD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Clean Page</title>
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, sans-serif; background: #f8fafc; color: #0f172a; }
    header { display: flex; align-items: center; justify-content: space-between; padding: 16px 24px; background: #ffffff; border-bottom: 1px solid #e2e8f0; }
    .actions { display: flex; align-items: center; gap: 12px; }
    button { padding: 8px 14px; border: 1px solid #cbd5e1; border-radius: 6px; background: #0f172a; color: #ffffff; font-size: 14px; }
    button.secondary { background: #ffffff; color: #0f172a; }
    main { max-width: 720px; margin: 32px auto; padding: 24px; background: #ffffff; border-radius: 10px; border: 1px solid #e2e8f0; }
    img { display: block; width: 48px; height: 48px; border-radius: 8px; }
  </style>
</head>
<body>
  <header>
    <div style="display:flex;align-items:center;gap:12px;">
      <img alt="Logo" src="data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='48' height='48'><rect width='48' height='48' fill='%232563eb' rx='8'/></svg>" />
      <h1 style="margin:0;font-size:18px;">Settings</h1>
    </div>
    <div class="actions">
      <button class="secondary">Cancel</button>
      <button>Save changes</button>
    </div>
  </header>
  <main>
    <p>All controls are aligned, legible, and fit cleanly inside both desktop and mobile viewports.</p>
  </main>
</body>
</html>
"""

_UGLY_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Broken Ugly Page</title>
  <style>
    body { margin: 0; font-family: system-ui, sans-serif; width: 1650px; background: #ffffff; }
    .toolbar { display: flex; align-items: flex-start; padding: 12px; gap: 8px; background: #f1f5f9; }
    #btn-low { margin-top: 22px; }
    .overlap-wrap { position: relative; height: 48px; margin: 16px; }
    .overlap-wrap button { position: absolute; top: 0; width: 120px; height: 36px; }
    #save { left: 10px; }
    #cancel { left: 50px; }
    .clipped { width: 90px; height: 20px; overflow: hidden; white-space: nowrap; margin: 16px; background: #fee2e2; }
    #offscreen { position: absolute; left: 1320px; top: 120px; }
  </style>
</head>
<body>
  <div class="toolbar">
    <button id="btn-ok">Home</button>
    <button id="btn-low">Profile</button>
    <img id="broken-logo" alt="Missing" src="/does-not-exist.png" />
  </div>
  <div class="overlap-wrap">
    <button id="save">Save</button>
    <button id="cancel">Cancel</button>
  </div>
  <div class="clipped">This readable label is way too long and gets clipped</div>
  <button id="offscreen">Hidden Offscreen Action</button>
  <script>console.error("BOOM_UI_ERROR");</script>
</body>
</html>
"""


def _has_browser() -> bool:
    try:
        _find_browser()
        return True
    except FileNotFoundError:
        return False


@unittest.skipUnless(_has_browser(), "No headless Chrome/Chromium binary installed")
class TestVisualProbeLive(unittest.TestCase):
    def test_clean_and_ugly_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "site"
            out = Path(tmp) / "out"
            root.mkdir()
            (root / "good.html").write_text(_GOOD_HTML, encoding="utf-8")
            (root / "ugly.html").write_text(_UGLY_HTML, encoding="utf-8")

            report = run_visual_probe(
                root,
                out,
                label="after",
                routes=("/good.html", "/ugly.html"),
                viewports=((1280, 800),),
            )
            self.assertTrue(report.ok, f"Probe failed: {report.error}")
            self.assertEqual(len(report.captures), 2)

            good, ugly = report.captures
            self.assertTrue(Path(good.screenshot_path).exists())
            self.assertGreater(Path(good.screenshot_path).stat().st_size, 1000)
            self.assertEqual(good.defect_count, 0, f"Unexpected good defects: {good}")

            self.assertTrue(Path(ugly.screenshot_path).exists())
            self.assertGreater(Path(ugly.screenshot_path).stat().st_size, 1000)
            a = ugly.dom_audit
            self.assertIsNotNone(a.get("horizontal_overflow"))
            self.assertTrue(a.get("broken_images"))
            self.assertTrue(a.get("overlapping_interactive"))
            self.assertTrue(a.get("clipped_text"))
            self.assertTrue(a.get("offscreen_controls"))
            self.assertTrue(a.get("misaligned_siblings"))
            self.assertTrue(any("BOOM_UI_ERROR" in e for e in ugly.console_errors))

            self.assertIsNotNone(shutil.which("python3"))


if __name__ == "__main__":
    unittest.main()
