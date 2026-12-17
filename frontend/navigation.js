export default function ({data}) {
    const storageKey = "abendzettel.navigation";
    const entryKey = "abendzettelEntry";
    const identity = url => {
        if (data.entity) return data.entity;
        const parsed = new URL(url);
        return parsed.pathname + ["kind", "id", "name"].map(key => parsed.searchParams.get(key) || "").join("|");
    };
    let saved;
    try {
        saved = JSON.parse(sessionStorage.getItem(storageKey) || '{"entries":{}}');
    } catch (error) {
        console.warn("Return navigation unavailable: browser storage could not be read.", error);
        return;
    }
    const key = identity(location.href);
    let entry = saved.entries[saved.pending || history.state?.[entryKey]];
    delete saved.pending;
    if (!entry || entry.key !== key) {
        const last = saved.entries[saved.current];
        entry = last?.key === key ? last : {
            id: crypto.randomUUID(), key, previous: last?.id,
        };
    }
    saved.current = entry.id;
    saved.entries[entry.id] = entry;
    const save = () => {
        const url = new URL(location.href);
        for (const [key, values] of Object.entries(data.filters)) {
            if (url.searchParams.has(key)) continue;
            for (const value of Array.isArray(values) ? values : [values]) url.searchParams.append(key, value);
        }
        entry.url = url.href;
        entry.label = document.querySelector('[data-testid="stAppViewContainer"] h1')?.textContent || document.title;
        try {
            sessionStorage.setItem(storageKey, JSON.stringify(saved));
            history.replaceState({...history.state, [entryKey]: entry.id}, "");
        } catch (error) {
            console.warn("Return navigation unavailable: browser storage could not be saved.", error);
        }
    };
    save();
    const previous = saved.entries[entry.previous];
    const back = document.querySelector("a[data-entity-back]");
    if (back && previous && new URL(previous.url).origin === location.origin) {
        back.href = previous.url;
        back.textContent = `← Zurück zu ${previous.label}`;
    }
    const click = event => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const anchor = event.composedPath().find(node => node instanceof HTMLAnchorElement);
        if (!anchor) return;
        save();
        if (anchor === back && previous) {
            saved.pending = previous.id;
            try {
                sessionStorage.setItem(storageKey, JSON.stringify(saved));
            } catch (error) {
                console.warn("Return navigation context could not be saved.", error);
            }
        }
    };
    document.addEventListener("click", click, true);
    window.addEventListener("pagehide", save);
    return () => {
        document.removeEventListener("click", click, true);
        window.removeEventListener("pagehide", save);
    };
}
