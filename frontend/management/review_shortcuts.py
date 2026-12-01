"""Keyboard shortcuts for review decisions."""

import streamlit as st
import streamlit.components.v2 as components

_REVIEW_SHORTCUTS = components.component(
    "reconciliation_shortcuts",
    js="""
const instances = new WeakMap()
export default function ({parentElement, data, setTriggerValue}) {
    let state = instances.get(parentElement)
    if (!state) {
        state = {}
        state.handler = (event) => {
            const action = {ArrowLeft: "left", ArrowRight: "right", ArrowUp: "both"}[event.key]
            if (!action || state.locked || event.repeat || event.defaultPrevented ||
                event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || !state.enabled[action]) return
            const interactive = "input, textarea, select, button, a, summary, [contenteditable], " +
                "[role=grid], [role=gridcell], [role=tab], [role=tablist], [role=menu], [role=menuitem], " +
                "[role=listbox], [role=option], [role=combobox], [role=slider], [role=spinbutton], " +
                "[role=checkbox], [role=radio], [role=switch], [role=button], [role=tree], [role=treeitem], canvas"
            if (event.composedPath().some((node) => node instanceof Element && node.matches(interactive))) return
            event.preventDefault()
            state.locked = true
            state.send("action", action)
        }
        instances.set(parentElement, state)
        document.addEventListener("keydown", state.handler)
    }
    state.enabled = data.enabled
    state.send = setTriggerValue
    state.locked = false
    return () => {
        document.removeEventListener("keydown", state.handler)
        instances.delete(parentElement)
    }
}
""",
)


def review_shortcut(case_id: str, enabled: dict[str, bool]) -> str | None:
    """Return one enabled shortcut decision, ignoring interactive controls."""
    counter = st.session_state.get("_review_shortcut_render", 0) + 1
    st.session_state["_review_shortcut_render"] = counter
    result = _REVIEW_SHORTCUTS(
        key=f"review_shortcuts_{case_id}",
        data={"enabled": enabled, "render": counter},
        on_action_change=lambda: None,
    )
    return result.action
