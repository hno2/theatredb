"""Self-hosted, opt-out page-view analytics."""

import os
from uuid import UUID

import streamlit.components.v2 as components

_TRACKER_JS = """
export default function({data}) {
    if (location.hostname !== "theater.simonklug.de" ||
        ["1", "yes"].includes(navigator.doNotTrack) || window.doNotTrack === "1") return;
    try {
        if (localStorage.getItem("umami.disabled")) return;
    } catch (error) {
        console.error("Umami disabled: browser storage unavailable", error);
        return;
    }
    if (document.getElementById("theaterdb-umami")) return;
    window.theaterdbUmamiBeforeSend = (_type, payload) => ({...payload, referrer: ""});
    const script = document.createElement("script");
    script.id = "theaterdb-umami";
    script.src = "https://analytics.theater.simonklug.de/script.js";
    script.referrerPolicy = "no-referrer";
    script.dataset.websiteId = data.websiteId;
    script.dataset.excludeSearch = "true";
    script.dataset.excludeHash = "true";
    script.dataset.doNotTrack = "true";
    script.dataset.beforeSend = "theaterdbUmamiBeforeSend";
    script.defer = true;
    document.head.appendChild(script);
}
"""
_TRACKER = components.component("umami_tracker", js=_TRACKER_JS)

_OPT_OUT_JS = """
export default function({parentElement}) {
    const button = parentElement.querySelector("button");
    const status = parentElement.querySelector("p");
    try {
        const disabled = !!localStorage.getItem("umami.disabled");
        button.textContent = disabled ? "Nutzungsanalyse aktivieren" : "Nutzungsanalyse deaktivieren";
        status.textContent = disabled ? "Die Nutzungsanalyse ist in diesem Browser deaktiviert." :
            "Die Nutzungsanalyse ist in diesem Browser aktiviert, sofern Do Not Track nicht eingeschaltet ist.";
        button.onclick = () => {
            try {
                if (disabled) localStorage.removeItem("umami.disabled");
                else localStorage.setItem("umami.disabled", "1");
                location.reload();
            } catch (error) {
                status.textContent = "Die Einstellung konnte nicht gespeichert werden. Bitte Browserspeicher zulassen.";
                console.error("Umami preference could not be saved", error);
            }
        };
    } catch (error) {
        button.disabled = true;
        status.textContent = "Browserspeicher nicht verfügbar; die Nutzungsanalyse ist deaktiviert.";
        console.error("Umami preference unavailable", error);
    }
}
"""
_OPT_OUT = components.component(
    "umami_opt_out",
    html='<button type="button"></button><p role="status"></p>',
    js=_OPT_OUT_JS,
)


def website_id() -> str | None:
    """Return the configured website ID, rejecting invalid configuration."""
    value = os.getenv("UMAMI_WEBSITE_ID", "").strip()
    return str(UUID(value)) if value else None


def render_tracker() -> None:
    """Load the tracker once per browser page when configured."""
    if value := website_id():
        _TRACKER(key="umami_tracker", data={"websiteId": value})


def render_opt_out() -> None:
    """Allow visitors to opt out or back in on this browser."""
    if website_id():
        _OPT_OUT(key="umami_opt_out")
