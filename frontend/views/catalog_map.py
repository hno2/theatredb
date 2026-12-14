"""Interactive theatre map with viewport changes sent back to the catalog."""

import math

import streamlit as st
import streamlit.components.v2 as components


def parse_bbox(value: str | None) -> dict[str, float] | None:
    """Parse west,south,east,north bounds, allowing antimeridian crossings."""
    if not value:
        return None
    try:
        west, south, east, north = (float(part) for part in value.split(","))
    except ValueError:
        raise ValueError("Invalid map bounding box") from None
    if (
        not all(math.isfinite(part) for part in (west, south, east, north))
        or not -90 <= south < north <= 90
        or not -540 <= west <= 540
        or not west < east <= west + 360
    ):
        raise ValueError("Invalid map bounding box")
    return {"west": west, "south": south, "east": east, "north": north}


def _update_bbox(key: str) -> None:
    viewport = st.session_state[key].get("viewport")
    if viewport:
        parts = [f"{float(viewport[name]):.5f}".rstrip("0").rstrip(".") for name in ("west", "south", "east", "north")]
        bbox = ",".join("0" if part == "-0" else part for part in parts)
        parse_bbox(bbox)
        st.query_params["bbox"] = bbox


_MAP = components.component(
    "catalog_theatre_map",
    html="""<div class="map" role="region" aria-label="Theater auf der Karte"></div>
        <p class="error" role="alert"></p>""",
    css=""".map { height: 380px; width: 100%; }
        .error:empty { display: none; }""",
    js="""
const instances = new WeakMap()
export default function ({parentElement, data, setStateValue}) {
    let state = instances.get(parentElement)
    if (state) {
        state.send = setStateValue
        state.data = data
        state.update()
        return
    }
    state = {data, send: setStateValue, disposed: false, highlighted: null}
    instances.set(parentElement, state)
    const root = parentElement.getRootNode()
    const base = new URL("app/static/maplibre/", document.baseURI)
    const stylesheet = document.createElement("link")
    stylesheet.rel = "stylesheet"
    stylesheet.href = new URL("maplibre-gl.css", base).href
    root.appendChild(stylesheet)
    state.highlight = (id) => {
        if (!state.map || !state.map.getSource("theatres") || state.highlighted === id) return
        if (state.highlighted) state.map.setFeatureState({source: "theatres", id: state.highlighted}, {highlighted: false})
        state.highlighted = id
        if (id) state.map.setFeatureState({source: "theatres", id}, {highlighted: true})
    }
    state.find = node => {
        if (!(node instanceof Element)) return null
        const card = node.closest('[class*="st-key-theatre-card-"]')
        return card ? state.data.cards[Array.from(card.classList).find(name => name.startsWith("st-key-theatre-card-"))] : null
    }
    state.over = event => { state.pointer = state.find(event.target); state.highlight(state.pointer ?? state.focus ?? null) }
    state.out = event => { state.pointer = state.find(event.relatedTarget); state.highlight(state.pointer ?? state.focus ?? null) }
    state.focusIn = event => { state.focus = state.find(event.target); state.highlight(state.pointer ?? state.focus ?? null) }
    state.focusOut = event => { state.focus = state.find(event.relatedTarget); state.highlight(state.pointer ?? state.focus ?? null) }
    document.addEventListener("pointerover", state.over)
    document.addEventListener("pointerout", state.out)
    document.addEventListener("focusin", state.focusIn)
    document.addEventListener("focusout", state.focusOut)
    state.update = () => {
        if (!state.map || !state.map.getSource("theatres")) return
        const container = parentElement.querySelector(".map")
        if (container.style.height !== `${state.data.height}px`) {
            container.style.height = `${state.data.height}px`
            state.map.resize()
        }
        const signature = JSON.stringify(state.data.points)
        if (state.signature !== signature) {
            state.signature = signature
            const features = [...state.data.points].sort((a, b) => (a.draw_order || 0) - (b.draw_order || 0)).map(point => ({
                type: "Feature", id: point.id,
                geometry: {type: "Point", coordinates: [point.lon, point.lat]},
                properties: {
                    name: point.name, city: point.city || "",
                color: Array.isArray(point.color)
                    ? `rgba(${point.color[0]},${point.color[1]},${point.color[2]},${point.color[3] / 255})`
                    : (point.color || "#1d5c4a"),
                    radius: point.radius || 6
                }
            }))
            state.map.getSource("theatres").setData({type: "FeatureCollection", features})
        }
        if (state.highlighted && !Object.values(state.data.cards).includes(state.highlighted)) {
            state.pointer = state.focus = null
            state.highlight(null)
        }
        if (state.language !== state.data.language || state.label !== state.data.label) {
            state.language = state.data.language
            state.label = state.data.label
            parentElement.querySelector(".map").setAttribute("aria-label",
                state.label || (state.language === "de" ? "Theater auf der Karte" : "Theatres on the map"))
            for (const [selector, de, en] of [
                [".maplibregl-ctrl-zoom-in", "Vergrößern", "Zoom in"],
                [".maplibregl-ctrl-zoom-out", "Verkleinern", "Zoom out"]
            ]) {
                const button = parentElement.querySelector(selector)
                if (button) {
                    const label = state.language === "de" ? de : en
                    button.setAttribute("aria-label", label)
                    button.setAttribute("title", label)
                }
            }
            for (const layer of state.map.getStyle().layers) {
                if (layer.type === "symbol" && layer.layout && layer.layout["text-field"]
                    && layer.id !== "housenumber") {
                    state.map.setLayoutProperty(layer.id, "text-field",
                        ["coalesce", ["get", "name:" + state.language], ["get", "name"]])
                }
            }
        }
        const sameBounds = state.data.bbox && state.lastBounds && state.data.bbox.split(",")
            .every((value, index) => Math.abs(Number(value) - Number(state.lastBounds.split(",")[index])) < 0.00001)
        if (state.data.bbox && state.lastBounds && !sameBounds) {
            const [west, south, east, north] = state.data.bbox.split(",").map(Number)
            state.map.fitBounds([[west, south], [east, north]], {duration: 0})
        }
    }
    import(new URL("maplibre-gl.mjs", base).href).then(maplibre => {
        if (state.disposed) return
        const bbox = state.data.bbox
        const map = new maplibre.Map({
            container: parentElement.querySelector(".map"),
            style: "https://styles.maptoolkit.org/light.json",
            attributionControl: {compact: false},
            center: [10.5, 51], zoom: 4,
            bearing: 0, pitch: 0, renderWorldCopies: false
        })
        state.map = map
        map.addControl(new maplibre.NavigationControl({showCompass: false}))
        map.on("load", () => {
            map.addSource("theatres", {type: "geojson", data: {type: "FeatureCollection", features: []}})
            map.addLayer({id: "theatres", type: "circle", source: "theatres", paint: {
                "circle-radius": ["case", ["boolean", ["feature-state", "highlighted"], false], 11, ["get", "radius"]],
                "circle-color": ["case", ["boolean", ["feature-state", "highlighted"], false], "#ffaa00", ["get", "color"]],
                "circle-stroke-color": "#ffffff", "circle-stroke-width": 1
            }})
            const popup = new maplibre.Popup({closeButton: false, closeOnClick: false})
            map.on("mousemove", "theatres", event => {
                const feature = event.features[0]
                const label = document.createElement("div")
                label.textContent = [feature.properties.name, feature.properties.city].filter(Boolean).join(" · ")
                popup.setLngLat(feature.geometry.coordinates).setDOMContent(label).addTo(map)
                map.getCanvas().style.cursor = "pointer"
            })
            map.on("mouseleave", "theatres", () => { popup.remove(); map.getCanvas().style.cursor = "" })
            map.on("click", "theatres", event => {
                if (state.data.selectable) state.send("selected", String(event.features[0].id))
            })
            state.update()
            if (bbox) {
                const [west, south, east, north] = bbox.split(",").map(Number)
                map.fitBounds([[west, south], [east, north]], {duration: 0})
            } else if (state.data.zoom && state.data.points.length === 1) {
                map.jumpTo({center: [state.data.points[0].lon, state.data.points[0].lat], zoom: state.data.zoom})
            } else if (state.data.points.length) {
                const bounds = new maplibre.LngLatBounds()
                state.data.points.forEach(point => bounds.extend([point.lon, point.lat]))
                map.fitBounds(bounds, {padding: 35, maxZoom: 10, duration: 0})
            }
            sendBounds()
        })
        function sendBounds() {
            if (!state.data.viewport) return
            const b = map.getBounds()
            const span = b.getEast() - b.getWest()
            const west = span >= 360 ? -180 : ((b.getWest() + 180) % 360 + 360) % 360 - 180
            const viewport = {
                south: Math.max(-90, b.getSouth()), north: Math.min(90, b.getNorth()),
                west, east: span >= 360 ? 180 : west + span
            }
            const serialized = [viewport.west, viewport.south, viewport.east, viewport.north]
                .map(value => String(Number(value.toFixed(5)))).join(",")
            if (serialized === state.lastBounds) return
            state.lastBounds = serialized
            clearTimeout(state.timer)
            state.timer = setTimeout(() => state.send("viewport", viewport), 150)
        }
        map.on("moveend", sendBounds)
    }).catch(error => {
        parentElement.querySelector(".error").textContent = "Karte konnte nicht geladen werden: " + error.message
    })
    return () => {
        state.disposed = true
        clearTimeout(state.timer)
        document.removeEventListener("pointerover", state.over)
        document.removeEventListener("pointerout", state.out)
        document.removeEventListener("focusin", state.focusIn)
        document.removeEventListener("focusout", state.focusOut)
        if (state.map) state.map.remove()
        stylesheet.remove()
        instances.delete(parentElement)
    }
}
""",
)


def theatre_map(
    points: list[dict],
    entries: list[dict] | None = None,
    bbox: str | None = None,
    key: str = "theatre_map",
    *,
    height: int = 380,
    zoom: int | None = None,
    selectable: bool = False,
    label: str | None = None,
) -> str | None:
    """Render theatre locations, optionally tracking viewport and selected marker."""
    result = _MAP(
        key=key,
        data={
            "points": points,
            "cards": {f"st-key-theatre-card-{row['id']}": str(row["id"]) for row in entries or []},
            "bbox": bbox,
            "language": "en" if st.session_state.get("_language_english") else "de",
            "height": height,
            "zoom": zoom,
            "selectable": selectable,
            "viewport": entries is not None,
            "label": label,
        },
        on_viewport_change=(lambda: _update_bbox(key)) if entries is not None else None,
        on_selected_change=(lambda: None) if selectable else None,
    )
    return result.get("selected") if selectable else None


def location_map(
    points: list[dict],
    *,
    key: str = "location_map",
    height: int = 380,
    zoom: int | None = None,
    label: str | None = None,
) -> None:
    """Render a location comparison with the shared Maptoolkit map component."""
    theatre_map(
        points,
        key=key,
        height=height,
        zoom=zoom,
        selectable=False,
        label=label,
    )
