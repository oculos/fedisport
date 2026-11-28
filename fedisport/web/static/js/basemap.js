// The route on a street map (MapLibre GL + OpenStreetMap vector tiles from this server).
// Progressive: the SVG sketch stays underneath and is only hidden once the map has
// loaded, so no WebGL, no tiles or no JavaScript all still show a route.
import { LngLatBounds, Map, NavigationControl, Popup } from "/static/vendor/maplibre/dist/maplibre-gl.mjs";

const box = document.querySelector("[data-basemap]");
if (box && window.basemaps) start(box);

function themeFlavor() {
  const set = document.documentElement.getAttribute("data-theme");
  if (set === "light" || set === "dark") return set;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function cssVar(name, fallback) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
}

function collection(features) {
  return { type: "FeatureCollection", features: features };
}

function start(box) {
  let data;
  try { data = JSON.parse(box.getAttribute("data-basemap")); } catch (e) { return; }
  const origin = window.location.origin;
  const segments = collection(data.segments.map((s) => ({
    type: "Feature", properties: { step: s.step },
    geometry: { type: "LineString", coordinates: s.coords },
  })));
  const markers = collection(data.markers.map((m) => ({
    type: "Feature", properties: { label: m[2] },
    geometry: { type: "Point", coordinates: [m[0], m[1]] },
  })));
  const hidden = collection((data.hidden || []).map((coords) => ({
    type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: coords },
  })));  // only present on the owner's own page
  let focus = collection([]);

  // The whole style, route included, is rebuilt from the current theme's colours, so a
  // theme switch is one setStyle() call (MapLibre diffs it and keeps the view).
  function style() {
    const flavor = themeFlavor();
    const dark = flavor === "dark";
    const neutral = cssVar("--route", "#888");  // no speed data (step -1)
    const ink = cssVar("--ink", dark ? "#eee" : "#222");
    const surface = cssVar("--surface", dark ? "#111" : "#fff");
    const steps = [];
    for (let i = 0; i <= 8; i++) steps.push(i, cssVar("--pace-" + i, neutral));
    const round = { "line-cap": "round", "line-join": "round" };
    return {
      version: 8,
      glyphs: origin + "/static/vendor/basemaps-assets/fonts/{fontstack}/{range}.pbf",
      sprite: origin + "/static/vendor/basemaps-assets/sprites/v4/" + flavor,
      sources: {
        protomaps: { type: "vector", tiles: [origin + "/tiles/{z}/{x}/{y}.mvt"], maxzoom: data.maxzoom },
        route: { type: "geojson", data: segments },
        hidden: { type: "geojson", data: hidden },
        km: { type: "geojson", data: markers },
        focus: { type: "geojson", data: focus },
      },
      layers: window.basemaps.layers("protomaps", window.basemaps.namedFlavor(flavor), { lang: "en" }).concat([
        { id: "hidden", type: "line", source: "hidden", layout: round,
          paint: { "line-color": ink, "line-opacity": 0.5, "line-width": 3.5, "line-dasharray": [0.3, 2.2] } },
        { id: "route-casing", type: "line", source: "route", layout: round,
          paint: { "line-color": surface, "line-width": 8, "line-opacity": 0.9 } },
        { id: "route", type: "line", source: "route", layout: round,
          paint: { "line-color": ["match", ["get", "step"], ...steps, neutral], "line-width": 4.5 } },
        { id: "focus", type: "line", source: "focus", layout: round,
          filter: ["==", ["geometry-type"], "LineString"],
          paint: { "line-color": ink, "line-width": 7, "line-opacity": 0.55 } },
        { id: "km", type: "circle", source: "km",
          paint: { "circle-radius": 9, "circle-color": surface, "circle-stroke-color": ink, "circle-stroke-width": 1.5 } },
        { id: "km-label", type: "symbol", source: "km",
          layout: { "text-field": ["get", "label"], "text-font": ["Noto Sans Medium"], "text-size": 11,
                    "text-allow-overlap": true, "text-ignore-placement": true },
          paint: { "text-color": ink } },
        { id: "dot", type: "circle", source: "focus", filter: ["==", ["geometry-type"], "Point"],
          paint: { "circle-radius": 7, "circle-color": ink, "circle-stroke-color": surface, "circle-stroke-width": 2 } },
      ]),
    };
  }

  let map;
  try {
    map = new Map({
      container: box,
      style: style(),
      bounds: new LngLatBounds([data.bounds[0], data.bounds[1]], [data.bounds[2], data.bounds[3]]),
      fitBoundsOptions: { padding: 36 },
      maxZoom: 17,
      attributionControl: false,  // credited in the caption under the map
      cooperativeGestures: true,  // page scroll and carousel swipes keep working
      dragRotate: false,
      pitchWithRotate: false,
    });
  } catch (e) {
    return;  // no WebGL: the sketch stays
  }
  map.touchZoomRotate.disableRotation();
  map.addControl(new NavigationControl({ showCompass: false }), "top-right");
  map.on("load", () => box.closest(".slide-map").classList.add("basemap-on"));

  // tap a spot: list the activities whose route passes through it
  if (data.near_base) {
    const popup = new Popup({ closeButton: false, maxWidth: "16rem" });
    map.on("click", (e) => {
      const link = document.createElement("a");
      link.href = data.near_base + "?near=" + e.lngLat.lat.toFixed(5) + "," + e.lngLat.lng.toFixed(5);
      link.textContent = "Activities through here →";
      popup.setLngLat(e.lngLat).setDOMContent(link).addTo(map);
    });
  }

  // follow the theme switch (app.js sets data-theme) and the OS setting under "auto"
  let current = themeFlavor();
  function restyle() {
    // wait a frame so the page's CSS variables have switched too
    requestAnimationFrame(() => {
      const next = themeFlavor();
      if (next !== current) { current = next; map.setStyle(style()); }
    });
  }
  new MutationObserver(restyle).observe(document.documentElement, { attributeFilter: ["data-theme"] });
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", restyle);

  // linked to the charts (app.js): a dot at the hovered distance, and ±150 m highlighted
  document.addEventListener("fedisport:route-focus", (e) => {
    const d = e.detail || {};
    const features = [];
    if (d.line && d.line.length > 1) {
      features.push({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: d.line } });
    }
    if (d.point) features.push({ type: "Feature", properties: {}, geometry: { type: "Point", coordinates: d.point } });
    focus = collection(features);
    const source = map.getSource("focus");
    if (source) source.setData(focus);
  });
}
