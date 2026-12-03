from pathlib import Path

AUDIT_JS = (Path(__file__).parent / "audit.js").read_text("utf-8")
AXE = Path(__file__).parent / "vendor" / "axe.min.js"      # optional: drop axe-core here to run it too


def audit(page):
    """Violations from the built-in audit (+ axe-core when vendored)."""
    found = page.evaluate(AUDIT_JS)
    if AXE.exists():
        page.add_script_tag(content=AXE.read_text("utf-8"))
        res = page.evaluate("axe.run(document, {runOnly: ['wcag2a','wcag2aa','wcag21a','wcag21aa']})")
        found += [{"rule": "axe:" + v["id"], "node": n["target"][0] if n["target"] else "", "detail": v["help"]} for v in res["violations"] for n in v["nodes"]]
    return found


def no_horizontal_scroll(page):
    return page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
