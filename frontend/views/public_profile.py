"""Shareable, deliberately limited public profile; diaries and reviews are never loaded."""

from urllib.parse import quote

import streamlit as st
import streamlit.components.v2 as components

from backend import profile_images, social
from backend.models import User
from backend.user_management import get_session
from frontend.auth import login_button, principal
from frontend.views.helpers import entity_link
from frontend.views.personal import save

_PROFILE_IMAGE = components.component(
    "public_profile_image",
    js="""
export default function ({parentElement, data, setStateValue}) {
    if (parentElement.firstElementChild?.getAttribute("src") === data.url) return
    const image = document.createElement("img")
    image.alt = "Profilbild"
    image.referrerPolicy = "no-referrer"
    image.width = image.height = 128
    image.style.cssText = "object-fit:cover;border-radius:50%"
    image.onload = () => setStateValue("error", null)
    image.onerror = () => setStateValue("error", "Das Profilbild konnte nicht geladen werden.")
    image.src = data.url
    parentElement.replaceChildren(image)
}
""",
)

handle = st.query_params.get("name", "")
with get_session() as session:
    profile = social.public_profile(session, handle)
if profile is None:
    st.title("Profil nicht gefunden")
    st.caption("Dieses Profil existiert nicht oder hat keinen öffentlichen Nutzernamen.")
    st.stop()

st.title(profile["name"])
st.caption(f"@{profile['handle']}")
if profile["image_url"] and profile["image_url"].startswith(profile_images.PREFIX):
    try:
        path = profile_images.image_path(profile["image_url"])
        if path is not None:
            st.image(path.read_bytes(), width=128, caption="Profilbild")
    except OSError, ValueError:
        st.warning("Das Profilbild konnte nicht geladen werden.")
elif profile["image_url"]:
    image = _PROFILE_IMAGE(
        key=f"profile_image_{profile['handle']}",
        data={"url": profile["image_url"].removeprefix("google:")},
        height=128,
        width=128,
        on_error_change=lambda: None,
    )
    if image.get("error"):
        st.warning(image["error"])
if profile["bio"]:
    st.text(profile["bio"])
st.link_button("Profil teilen", f"nutzer?name={quote(profile['handle'])}", icon=":material/share:")
st.caption("Zum Teilen den Link kopieren. Profil, erreichte Erfolge und veröffentlichte Listen sind öffentlich.")
user = principal()
if user is None:
    st.info("Anmelden, um eine Freundschaft anzufragen.")
    login_button("public_profile_login", intent={"kind": "profile", "target": profile["handle"]})
else:
    with get_session() as session:
        me = session.get(User, user.id)
        relationship = next(
            (row for row in social.friends(session, user.id) if row["handle"] == profile["handle"]), None
        )
    if me and me.handle == profile["handle"]:
        st.page_link("views/profile.py", label="Profil bearbeiten", icon=":material/edit:")
    elif relationship and relationship["state"] in {"friend", "outgoing"}:
        st.caption("Ihr seid befreundet." if relationship["state"] == "friend" else "Anfrage gesendet.")
    else:
        st.button(
            "Anfrage annehmen" if relationship else "Freund hinzufügen",
            icon=":material/person_add:",
            on_click=save,
            args=(social.request_friend, user.id, profile["handle"]),
            kwargs={"done": "Freundschaft aktualisiert"},
        )
st.subheader("Erfolge")
if not profile["achievements"]:
    st.caption("Noch keine Erfolge erreicht.")
for achievement in profile["achievements"]:
    with st.container(border=True):
        st.markdown(f":material/emoji_events: **{achievement['title']}**")
        if achievement["description"]:
            st.text(achievement["description"])
st.subheader("Listen")
if not profile["lists"]:
    st.caption("Noch keine öffentlichen Listen.")
for playlist in profile["lists"]:
    with st.expander(f"{playlist['name']} ({len(playlist['items'])})", icon=":material/list:"):
        if not playlist["items"]:
            st.caption("Noch keine Einträge.")
        for item in playlist["items"]:
            entity_link(item["title"], item["kind"], str(item["target_id"]))
