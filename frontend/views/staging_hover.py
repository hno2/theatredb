"""Forward owned production-card hover/focus events to the map fragment."""

import streamlit as st
import streamlit.components.v2 as components

_HOVER = components.component(
    "staging_card_hover",
    js="""
const instances = new WeakMap()
export default function ({parentElement, data, setStateValue}) {
    let state = instances.get(parentElement)
    if (!state) {
        state = {value: null}
        state.find = (node) => {
            if (!(node instanceof Element)) return null
            for (const [card, location] of Object.entries(state.cards)) {
                if (node.closest("." + CSS.escape(card))) return location
            }
            return null
        }
        state.update = () => {
            const value = state.pointer ?? state.focus ?? null
            if (value !== state.value) {
                state.value = value
                state.send("location", value)
            }
        }
        state.over = event => {
            state.pointer = state.find(event.target)
            state.update()
        }
        state.out = event => {
            state.pointer = state.find(event.relatedTarget)
            state.update()
        }
        state.focusIn = event => {
            state.focus = state.find(event.target)
            state.update()
        }
        state.focusOut = event => {
            state.focus = state.find(event.relatedTarget)
            state.update()
        }
        document.addEventListener("pointerover", state.over)
        document.addEventListener("pointerout", state.out)
        document.addEventListener("focusin", state.focusIn)
        document.addEventListener("focusout", state.focusOut)
        instances.set(parentElement, state)
    }
    state.cards = data.cards
    state.send = setStateValue
    return () => {
        document.removeEventListener("pointerover", state.over)
        document.removeEventListener("pointerout", state.out)
        document.removeEventListener("focusin", state.focusIn)
        document.removeEventListener("focusout", state.focusOut)
        instances.delete(parentElement)
    }
}
""",
)


def _update_location(key: str, selected_key: str) -> None:
    st.session_state[selected_key] = st.session_state[key].get("location")


def staging_hover(rows: list[dict], key: str) -> str | None:
    """Track hovered/focused locations using explicit, app-owned container keys."""
    selected_key = f"{key}_location"
    cards = {
        f"st-key-production-card-{row['id']}": str(row["organization_id"]) for row in rows if row.get("organization_id")
    }
    _HOVER(
        key=key,
        data={"cards": cards},
        on_location_change=lambda: _update_location(key, selected_key),
        height=0,
    )
    location = st.session_state.get(selected_key)
    return location if location in cards.values() else None
