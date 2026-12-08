import json
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - Run the component code with Node.

import pytest

from frontend import analytics

WEBSITE_ID = "94db1cb1-74f4-4a40-ad6c-962362670409"


def test_tracker_configuration(monkeypatch):
    calls = []
    monkeypatch.setattr(analytics, "_TRACKER", lambda **kwargs: calls.append(kwargs))
    monkeypatch.delenv("UMAMI_WEBSITE_ID", raising=False)
    analytics.render_tracker()
    assert not calls
    monkeypatch.setenv("UMAMI_WEBSITE_ID", WEBSITE_ID.upper())
    analytics.render_tracker()
    assert calls[0]["data"] == {"websiteId": WEBSITE_ID}
    monkeypatch.setenv("UMAMI_WEBSITE_ID", "invalid")
    with pytest.raises(ValueError):
        analytics.render_tracker()


def test_browser_tracking_and_opt_out():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the component JavaScript")
    js = """
const assert = require("node:assert/strict");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const tracker = new Function(input.tracker.replace("export default", "return"))();
const optOut = new Function(input.optOut.replace("export default", "return"))();
let disabled = false, reloads = 0, script;
global.location = {hostname: "theater.simonklug.de", reload: () => reloads++};
global.navigator = {doNotTrack: "0"};
global.window = {};
global.localStorage = {
  getItem: () => disabled ? "1" : null,
  setItem: () => { disabled = true; },
  removeItem: () => { disabled = false; }
};
global.document = {
  getElementById: () => script,
  createElement: () => ({dataset: {}}),
  head: {appendChild: element => { script = element; }}
};
const data = {websiteId: input.id};
tracker({data});
assert.equal(script.dataset.websiteId, input.id);
assert.equal(script.dataset.excludeSearch, "true");
assert.equal(script.dataset.excludeHash, "true");
assert.equal(window.theaterdbUmamiBeforeSend("event", {referrer: "secret"}).referrer, "");
const first = script;
tracker({data});
assert.equal(script, first);
const button = {}, status = {};
const parentElement = {querySelector: selector => selector === "button" ? button : status};
optOut({parentElement});
button.onclick();
assert.equal(disabled, true);
assert.equal(reloads, 1);
script = null;
tracker({data});
assert.equal(script, null);
optOut({parentElement});
button.onclick();
assert.equal(disabled, false);
navigator.doNotTrack = "1";
tracker({data});
assert.equal(script, null);
navigator.doNotTrack = "0";
location.hostname = "localhost";
tracker({data});
assert.equal(script, null);
"""
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - Fixed Node executable and test code.
        [node, "-e", js],
        input=json.dumps({"tracker": analytics._TRACKER_JS, "optOut": analytics._OPT_OUT_JS, "id": WEBSITE_ID}),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
