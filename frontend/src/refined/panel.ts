// Market-panel dashboard: types, API client and Bosnian formatting. Read-only (GET only).

export type Speed = "brzo" | "srednje" | "sporo" | "izbjegavaj";
export type Confidence = "nema dovoljno podataka" | "okvirno" | "pouzdano";
export type Trend = "up" | "down" | "flat" | null;
export type Level = "model" | "band" | "engine";

export type Metrics = {
  n: number;
  n_active: number;
  n_active_priced: number;
  n_gone: number;
  n_gone_confirmed: number;
  n_30d: number;
  price_median: number | null;
  price_p25: number | null;
  price_p75: number | null;
  gone_share_30d: number | null;
  median_days_on_market: number | null;
  last_price_median: number | null;
  n_last_price: number;
  avg_drop_pct: number | null;
  n_drop: number;
  price_cut_share: number | null;
  stock: number | null;
  stock_change_7d: number | null;
  stock_change_30d: number | null;
  stock_trend: Trend;
  stock_scope: "model";
  panel_days: number;
  turnover_days: number | null;
  turnover_upper_bound: boolean;
  confidence: Confidence;
  speed: Speed | null;
};
export type Group = Metrics & {
  model_key: string;
  label: string;
  band: string | null;
  year_from: number | null;
  year_to: number | null;
  engine: string | null;
};
export type Thresholds = {
  min_panel_days: number;
  min_gone: number;
  reliable_gone: number;
  reliable_panel_days: number;
  min_30d_cohort: number;
  fast_max_days: number;
  fast_min_share_30d: number;
  slow_min_days: number;
  slow_max_share_30d: number;
  avoid_stock_rise: number;
  avoid_avg_drop_pct: number;
  avoid_cut_share: number;
  active_days: number;
};
export type PanelModel = {
  key: string;
  label: string;
  make: string;
  model: string;
  generations: Record<string, [number, number]>;
  engine_hints: string[];
  year_hint: [number, number] | null;
  tracked_on_olx: boolean;
};
export type Overview = {
  level: Level;
  ranked: Group[];
  avoid: Group[];
  collecting: Group[];
  models_observed: number;
  models_tracked: number;
  panel_days: number;
  last_observed_on: string | null;
  ready: boolean;
  thresholds: Thresholds;
  caveats: string[];
  panel_installed: boolean;
  models: PanelModel[];
  models_without_olx_filter: number;
};
export type Ad = {
  listing_id: string;
  url: string;
  title: string | null;
  year: number | null;
  mileage: number | null;
  engine: string | null;
  gearbox: string | null;
  price: number | null;
  first_price: number | null;
  last_seen: string;
};
export type GoneAd = Ad & {
  gone_at: string;
  gone_basis: "confirmed" | "pending" | "window";
  days_listed: number | null;
};
export type Point = {
  price: number;
  km: number | null;
  year: number | null;
  state: "active" | "gone";
};
export type LookupFilters = {
  year_min: number | null;
  year_max: number | null;
  engine: string;
  km_max: number | null;
};
export type Lookup = {
  model: Omit<PanelModel, "tracked_on_olx">;
  filters: LookupFilters;
  summary: Metrics;
  stock_series: { day: string; stock: number }[];
  turnover: {
    estimated_days: number | null;
    arrivals_per_day: number | null;
    outflow_per_day: number | null;
    basis_days: number;
    upper_bound: boolean;
  };
  engines: { engine: string; n: number }[];
  points: Point[];
  by_year: { year: number; n: number; median: number | null }[];
  cheapest: Ad[];
  recently_gone: GoneAd[];
  thresholds: Thresholds;
  caveats: string[];
  panel_installed: boolean;
};

export type BrandItem = {
  brand_id: number;
  name: string;
  total: number;
  observed_on: string;
  previous_total: number | null;
  previous_on: string | null;
  change: number | null;
  change_pct: number | null;
  models: { key: string; label: string }[];
};
export type BrandOverview = {
  installed: boolean;
  observed_on: string | null;
  previous_on: string | null;
  brands: BrandItem[];
  summary: {
    brands: number;
    total_ads: number;
    comparable: {
      brands: number;
      now: number;
      previous: number;
      change: number;
      change_pct: number | null;
    } | null;
  };
  caveat: string;
  empty_state: string;
};

async function api<T>(path: string): Promise<T> {
  const r = await fetch(`/api/${path}`);
  if (!r.ok) {
    const e = await r.json().catch(() => ({}));
    throw new Error(typeof e.detail === "string" ? e.detail : "Zahtjev nije uspio.");
  }
  return r.json();
}

export const panel = {
  brands: () => api<BrandOverview>("panel/brands"),
  overview: (level: Level) => api<Overview>(`panel/overview?level=${level}`),
  models: () => api<{ models: PanelModel[] }>("panel/models"),
  lookup: (key: string, f: LookupFilters) => {
    const p = new URLSearchParams();
    if (f.year_min != null) p.set("year_min", String(f.year_min));
    if (f.year_max != null) p.set("year_max", String(f.year_max));
    if (f.engine) p.set("engine", f.engine);
    if (f.km_max != null) p.set("km_max", String(f.km_max));
    const q = p.toString();
    return api<Lookup>(
      `panel/models/${encodeURIComponent(key)}${q ? `?${q}` : ""}`,
    );
  },
};

export const EMPTY_STATE =
  "Podaci se skupljaju — prvi pouzdan poredak nakon ~3–4 sedmice praćenja.";

// Chrome reports bs-BA as supported but formats it with English/root patterns
// ("18,800", "2026 M12 14"), so no locale tag is reliable for Bosnian. Numbers use
// hr-BA (dot thousands, comma decimal), which Chrome renders correctly. Dates are
// assembled from numeric parts plus a Bosnian month table, so they never depend on
// browser locale data.
const NUM_LOCALE = "hr-BA";
const BS_MONTHS = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"] as const;
const nf = new Intl.NumberFormat(NUM_LOCALE, { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat(NUM_LOCALE, {
  maximumFractionDigits: 1,
  minimumFractionDigits: 1,
});
const sarajevoParts = new Intl.DateTimeFormat("en-US", {
  day: "numeric",
  month: "numeric",
  year: "numeric",
  timeZone: "Europe/Sarajevo",
});
export const n0 = (v: number | null | undefined) =>
  v == null ? "—" : nf.format(v);
export const km = (v: number | null | undefined) =>
  v == null ? "—" : `${nf.format(v)} KM`;
export const kms = (v: number | null | undefined) =>
  v == null ? "—" : `${nf.format(v)} km`;
export const pct = (v: number | null | undefined) =>
  v == null ? "—" : `${Math.round(v * 100)} %`;
export const signedPct = (v: number | null | undefined) =>
  v == null ? "—" : `${v > 0 ? "+" : v < 0 ? "−" : "±"}${Math.abs(Math.round(v * 100))} %`;
export const signedInt = (v: number | null | undefined) =>
  v == null ? "—" : `${v > 0 ? "+" : v < 0 ? "−" : "±"}${nf.format(Math.abs(v))}`;
export const signedPct1 = (v: number | null | undefined) =>
  v == null
    ? "—"
    : `${v > 0 ? "+" : v < 0 ? "−" : "±"}${nf1.format(Math.abs(v))} %`;
export const days = (v: number | null | undefined) =>
  v == null ? "—" : `${nf.format(Math.round(v))} ${Math.round(v) === 1 ? "dan" : "dana"}`;
export const dateBs = (v: string | null | undefined) => {
  if (!v) return "—";
  const parts = sarajevoParts.formatToParts(
    new Date(v.length === 10 ? `${v}T12:00:00Z` : v),
  );
  const get = (t: Intl.DateTimeFormatPartTypes) =>
    Number(parts.find((p) => p.type === t)?.value);
  return `${get("day")}. ${BS_MONTHS[get("month") - 1]} ${get("year")}.`;
};

// The sell-speed labels (brzo / sporo / izbjegavaj) are hidden while their formula is being reworked.
// The API still computes them; set this to false to show them again.
export const SPEED_LABELS_PAUSED: boolean = true;
export const SPEED_PAUSED_NOTE =
  "Oznake brzine prodaje su pauzirane dok se formula ne ažurira.";
/** Caveats of the pages that carried speed labels, with the pause note first. */
export const speedCaveats = (items: string[]) =>
  SPEED_LABELS_PAUSED ? [SPEED_PAUSED_NOTE, ...items] : items;

export const SPEED_TEXT: Record<Speed, string> = {
  brzo: "Brzo",
  srednje: "Srednje",
  sporo: "Sporo",
  izbjegavaj: "Izbjegavaj",
};
export const GONE_BASIS_TEXT: Record<GoneAd["gone_basis"], string> = {
  confirmed: "nestao (provjereno)",
  pending: "nedostupan, čeka potvrdu",
  window: "ispao s prve strane",
};
export const TREND_TEXT = { up: "raste", down: "pada", flat: "stabilno" } as const;

export const groupName = (g: Pick<Group, "label" | "band" | "engine">) =>
  [g.label, g.band, g.engine].filter(Boolean).join(" · ");

// "Škoda" = "skoda", "Mercedes-Benz" = "mercedes benz", "C-Klasa" = "cklasa".
const fold = (v: string) =>
  v.normalize("NFKD").toLowerCase().replace(/[^a-z0-9]/g, "");

/** The tracked model a ?marka=&model= link asks for, if we track it. */
export const findModel = (models: PanelModel[], make: string, model: string) =>
  models.find((m) => fold(m.make) === fold(make) && fold(m.model) === fold(model));

/** `?godina=2016` in a link means exactly that year. */
export const exactYearHref = (key: string, godina: string | null) => {
  const year = Number(godina);
  const exact = Number.isInteger(year) && year >= 1950 && year <= 2100;
  return checkHref({ model_key: key, year_from: exact ? year : null, year_to: exact ? year : null, engine: null });
};

export const checkHref = (g: Pick<Group, "model_key" | "year_from" | "year_to" | "engine">) => {
  const p = new URLSearchParams();
  if (g.year_from) p.set("year_min", String(g.year_from));
  if (g.year_to) p.set("year_max", String(g.year_to));
  if (g.engine && g.engine !== "motor nepoznat") p.set("engine", g.engine);
  const q = p.toString();
  return `/provjeri/${encodeURIComponent(g.model_key)}${q ? `?${q}` : ""}`;
};
