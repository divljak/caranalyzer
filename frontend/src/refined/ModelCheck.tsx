import { useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, Navigate, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { ChevronDown, ExternalLink, Search } from "lucide-react";
import {
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { QueryState, StateCard } from "./shared";
import {
  Caveats,
  PanelHeader,
  Reliability,
  SpeedBadge,
  TrendArrow,
} from "./PanelParts";
import {
  EMPTY_STATE,
  GONE_BASIS_TEXT,
  dateBs,
  days,
  exactYearHref,
  findModel,
  km,
  kms,
  n0,
  panel,
  pct,
  type Lookup,
  type LookupFilters,
  type PanelModel,
  type Point,
  speedCaveats,
} from "./panel";

// Validated (CVD + contrast) on the dark surface; shape is the second cue.
const ACTIVE = "#338ced";
const GONE = "#e76624";

const intOrNull = (v: string | null) => {
  if (!v) return null;
  const n = Number(v);
  return Number.isFinite(n) && n >= 0 ? Math.round(n) : null;
};

function filtersFrom(params: URLSearchParams): LookupFilters {
  return {
    year_min: intOrNull(params.get("year_min")),
    year_max: intOrNull(params.get("year_max")),
    engine: params.get("engine") ?? "",
    km_max: intOrNull(params.get("km_max")),
  };
}

export default function ModelCheck() {
  const { modelKey = "" } = useParams();
  const [params] = useSearchParams();
  const filters = filtersFrom(params);
  const models = useQuery({ queryKey: ["panel-models"], queryFn: panel.models, retry: false });
  const lookup = useQuery({
    queryKey: ["panel-model", modelKey, filters],
    queryFn: () => panel.lookup(modelKey, filters),
    enabled: Boolean(modelKey),
    retry: false,
  });
  const d = lookup.data;
  // ?marka=&model=&godina= (the Telegram digest): open the matching model's check.
  const marka = params.get("marka") ?? "";
  const modelName = params.get("model") ?? "";
  const linked = !modelKey && Boolean(marka && modelName);
  const match = linked ? findModel(models.data?.models ?? [], marka, modelName) : undefined;
  if (match) return <Navigate to={exactYearHref(match.key, params.get("godina"))} replace />;
  return (
    <>
      <PanelHeader
        title="Provjeri model"
        thresholds={d?.thresholds}
        meta={
          <>
            <span>Tražene cijene u KM</span>
            <span className="meta-dot">·</span>
            {d ? d.model.label : "izaberi model i filtere"}
          </>
        }
      />
      <Caveats
        items={speedCaveats(
          d?.caveats ?? ["Nestao oglas ≠ potvrđena prodaja.", "Cijene su tražene, ne prodajne."],
        )}
      />
      <CheckFilters
        key={`${modelKey}?${params.toString()}`}
        modelKey={modelKey}
        filters={filters}
        models={models.data?.models ?? []}
        engines={d?.engines ?? []}
      />
      {!modelKey && !linked && (
        <StateCard title="Izaberi model">
          <p>Izaberi jedan od praćenih modela i po želji godište, motor i najviše kilometara.</p>
        </StateCard>
      )}
      {linked && <QueryState query={models} label="praćene modele" />}
      {linked && models.data && (
        <StateCard title="Ovaj model se ne prati">
          <p>
            {marka} {modelName} nije među praćenim modelima, pa za njega nema provjere. Izaberi drugi model.
          </p>
        </StateCard>
      )}
      {modelKey && <QueryState query={lookup} label="model" />}
      {d && <Result d={d} />}
    </>
  );
}

function CheckFilters({
  modelKey,
  filters,
  models,
  engines,
}: {
  modelKey: string;
  filters: LookupFilters;
  models: PanelModel[];
  engines: { engine: string; n: number }[];
}) {
  const navigate = useNavigate();
  const [draft, setDraft] = useState({
    model: modelKey,
    year_min: filters.year_min?.toString() ?? "",
    year_max: filters.year_max?.toString() ?? "",
    engine: filters.engine,
    km_max: filters.km_max?.toString() ?? "",
  });
  const model = models.find((m) => m.key === draft.model);
  const engineOptions = [
    ...new Set([
      ...(draft.model === modelKey ? engines.map((e) => e.engine) : []),
      ...(model?.engine_hints ?? []),
      ...(draft.engine ? [draft.engine] : []),
    ]),
  ];
  const counts = new Map(engines.map((e) => [e.engine, e.n]));
  const thisYear = new Date().getFullYear();
  // A linked or typed year outside the usual list must still show as selected.
  const newest = Math.max(thisYear, filters.year_min ?? thisYear, filters.year_max ?? thisYear);
  const oldest = Math.min(1995, filters.year_min ?? 1995, filters.year_max ?? 1995);
  const years = Array.from({ length: newest - oldest + 1 }, (_, i) => newest - i);
  const invalid =
    draft.year_min !== "" && draft.year_max !== "" && Number(draft.year_min) > Number(draft.year_max);
  const makes = [...new Set(models.map((m) => m.make))];
  function submit(e: FormEvent) {
    e.preventDefault();
    if (!draft.model || invalid) return;
    const p = new URLSearchParams();
    if (draft.year_min) p.set("year_min", draft.year_min);
    if (draft.year_max) p.set("year_max", draft.year_max);
    if (draft.engine && draft.model === modelKey) p.set("engine", draft.engine);
    if (draft.km_max) p.set("km_max", draft.km_max);
    const q = p.toString();
    navigate(`/provjeri/${encodeURIComponent(draft.model)}${q ? `?${q}` : ""}`);
  }
  const set = (patch: Partial<typeof draft>) => setDraft((x) => ({ ...x, ...patch }));
  return (
    <form className="surface-card check-filters" onSubmit={submit} aria-label="Filteri modela">
      <label className="check-model">
        Model
        <div className="select-wrap">
          <select
            value={draft.model}
            required
            onChange={(e) => set({ model: e.target.value, engine: "" })}
          >
            <option value="">Izaberi model</option>
            {makes.map((make) => (
              <optgroup key={make} label={make}>
                {models
                  .filter((m) => m.make === make)
                  .map((m) => (
                    <option key={m.key} value={m.key}>
                      {m.label}
                    </option>
                  ))}
              </optgroup>
            ))}
          </select>
          <ChevronDown size={15} />
        </div>
      </label>
      {(["year_min", "year_max"] as const).map((k) => (
        <label key={k}>
          {k === "year_min" ? "Godište od" : "Godište do"}
          <div className="select-wrap">
            <select value={draft[k]} onChange={(e) => set({ [k]: e.target.value })}>
              <option value="">bilo koje</option>
              {years.map((y) => (
                <option key={y} value={y}>
                  {y}
                </option>
              ))}
            </select>
            <ChevronDown size={15} />
          </div>
        </label>
      ))}
      <label>
        Motor
        <div className="select-wrap">
          <select value={draft.engine} onChange={(e) => set({ engine: e.target.value })}>
            <option value="">svi motori</option>
            {engineOptions.map((e) => (
              <option key={e} value={e}>
                {e}
                {counts.has(e) ? ` (${counts.get(e)})` : ""}
              </option>
            ))}
          </select>
          <ChevronDown size={15} />
        </div>
      </label>
      <label>
        Najviše km
        <input
          type="number"
          inputMode="numeric"
          min="0"
          step="1000"
          placeholder="npr. 200000"
          value={draft.km_max}
          onChange={(e) => set({ km_max: e.target.value })}
        />
      </label>
      <button className="primary" disabled={!draft.model || invalid}>
        <Search size={16} /> Provjeri
      </button>
      {model && Object.keys(model.generations).length > 0 && (
        <div className="generation-chips" aria-label="Generacije">
          {Object.entries(model.generations).map(([name, [from, to]]) => (
            <button
              type="button"
              key={name}
              className="chip-button"
              onClick={() => set({ year_min: String(from), year_max: String(Math.min(to, thisYear)) })}
            >
              {name} · {from}–{to}
            </button>
          ))}
        </div>
      )}
      {invalid && <p className="form-error">Godište od mora biti manje ili jednako godištu do.</p>}
    </form>
  );
}

function Result({ d }: { d: Lookup }) {
  const s = d.summary;
  if (s.n === 0)
    return (
      <StateCard title={EMPTY_STATE}>
        <p>
          Za {d.model.label}
          {d.filters.year_min || d.filters.year_max || d.filters.engine || d.filters.km_max
            ? " s ovim filterima"
            : ""}{" "}
          još nema praćenih oglasa (n = 0).
        </p>
        {!d.panel_installed && <p>Tabele panela još nisu instalirane u bazi (migracija nije primijenjena).</p>}
      </StateCard>
    );
  return (
    <>
      <p className="panel-n-line">
        <strong>n = {s.n}</strong> praćenih oglasa: {s.n_active} aktivnih, {s.n_gone} nestalih sa poznatim početkom
        ({s.n_gone_confirmed} provjereno na stranici oglasa) · {s.panel_days}{" "}
        {s.panel_days === 1 ? "dan" : "dana"} praćenja
      </p>
      <section className="stat-cards" aria-label="Sažetak">
        <article className="stat-card">
          <h3>Tražena cijena (medijan)</h3>
          <strong>{km(s.price_median)}</strong>
          <p>
            Raspon srednjih 50 %: {s.price_p25 == null ? "—" : `${n0(s.price_p25)}–${n0(s.price_p75)} KM`}
          </p>
          <small>n = {s.n_active_priced} aktivnih oglasa s cijenom</small>
        </article>
        <article className="stat-card">
          <h3>Zadnja cijena prije nestanka</h3>
          <strong>{km(s.last_price_median)}</strong>
          <p>
            Prosječno spuštanje: {s.avg_drop_pct == null ? "—" : `${s.avg_drop_pct} %`} (n = {s.n_drop}) ·{" "}
            {pct(s.price_cut_share)} oglasa spustilo cijenu
          </p>
          <small>n = {s.n_last_price} nestalih oglasa s cijenom</small>
        </article>
        <article className="stat-card">
          <h3>Brzina nestajanja</h3>
          <strong>{days(s.median_days_on_market)}</strong>
          <p>
            medijan · {pct(s.gone_share_30d)} nestalo u 30 dana
            {s.gone_share_30d == null ? ` (ishod poznat za ${s.n_30d}, treba ${d.thresholds.min_30d_cohort})` : ` (od ${s.n_30d})`}
          </p>
          <div className="stat-row">
            <SpeedBadge speed={s.speed} />
            <Reliability n={s.n_gone} confidence={s.confidence} />
          </div>
        </article>
        <article className="stat-card">
          <h3>Trenutno na lageru</h3>
          <strong>{n0(s.stock)}</strong>
          <div className="stat-row">
            <TrendArrow trend={s.stock_trend} change={s.stock_change_30d ?? s.stock_change_7d} />
            <small>{s.stock_change_30d != null ? "u 30 dana" : s.stock_change_7d != null ? "u 7 dana" : ""}</small>
          </div>
          <small>
            Cijeli model na OLX-u, bez filtera.
            {d.turnover.estimated_days != null &&
              ` Procjena iz zalihe i priliva: ~${d.turnover.estimated_days} dana${d.turnover.upper_bound ? " (gornja granica)" : ""}.`}
          </small>
        </article>
      </section>
      <section className="chart-grid">
        <PriceChart
          title="Cijena prema kilometraži"
          points={d.points.filter((p) => p.km != null)}
          x="km"
          xLabel="km"
        />
        <PriceChart title="Cijena prema godištu" points={d.points.filter((p) => p.year != null)} x="year" xLabel="godište" />
      </section>
      {d.by_year.length > 0 && (
        <details className="surface-card panel-section">
          <summary>Medijan tražene cijene po godištu (aktivni oglasi)</summary>
          <div className="panel-table-wrap">
            <table className="panel-table compact">
              <thead>
                <tr>
                  <th scope="col">Godište</th>
                  <th scope="col">Medijan</th>
                  <th scope="col">n</th>
                </tr>
              </thead>
              <tbody>
                {d.by_year.map((y) => (
                  <tr key={y.year}>
                    <th scope="row">{y.year}</th>
                    <td>{km(y.median)}</td>
                    <td>{y.n}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
      <section className="surface-card panel-section" aria-label="Najjeftiniji aktivni oglasi">
        <div className="section-heading">
          <h2>Najjeftiniji aktivni oglasi</h2>
          <span className="muted-text">{d.cheapest.length} prikazano</span>
        </div>
        {d.cheapest.length ? (
          <div className="panel-table-wrap" tabIndex={0}>
            <table className="panel-table compact">
              <thead>
                <tr>
                  <th scope="col">Oglas</th>
                  <th scope="col">Godište</th>
                  <th scope="col">Km</th>
                  <th scope="col">Motor</th>
                  <th scope="col">Cijena</th>
                </tr>
              </thead>
              <tbody>
                {d.cheapest.map((a) => (
                  <tr key={a.listing_id}>
                    <th scope="row">
                      <a href={a.url} target="_blank" rel="noopener noreferrer">
                        {a.title || `Oglas ${a.listing_id}`} <ExternalLink size={12} aria-label="otvara OLX" />
                      </a>
                      <small>viđen {dateBs(a.last_seen)}</small>
                    </th>
                    <td>{a.year ?? "—"}</td>
                    <td>{kms(a.mileage)}</td>
                    <td>{a.engine ?? "—"}</td>
                    <td className="num">{km(a.price)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted-text">Nema aktivnih oglasa s cijenom za ove filtere.</p>
        )}
      </section>
      <section className="surface-card panel-section" aria-label="Nedavno nestali oglasi">
        <div className="section-heading">
          <h2>Nedavno nestali oglasi</h2>
          <span className="muted-text">nestao ≠ prodan</span>
        </div>
        {d.recently_gone.length ? (
          <div className="panel-table-wrap" tabIndex={0}>
            <table className="panel-table compact">
              <thead>
                <tr>
                  <th scope="col">Oglas</th>
                  <th scope="col">Godište · km</th>
                  <th scope="col">Zadnja cijena</th>
                  <th scope="col">Dana na tržištu</th>
                  <th scope="col">Nestao</th>
                </tr>
              </thead>
              <tbody>
                {d.recently_gone.map((a) => (
                  <tr key={a.listing_id}>
                    <th scope="row">
                      <a href={a.url} target="_blank" rel="noopener noreferrer">
                        {a.title || `Oglas ${a.listing_id}`} <ExternalLink size={12} aria-label="otvara OLX" />
                      </a>
                      <small>{a.engine ?? "motor nepoznat"}</small>
                    </th>
                    <td>
                      {a.year ?? "—"} · {kms(a.mileage)}
                    </td>
                    <td className="num">
                      {km(a.price)}
                      {a.first_price != null && a.price != null && a.first_price > a.price && (
                        <small>prvo {km(a.first_price)}</small>
                      )}
                    </td>
                    <td>{a.days_listed == null ? "početak nepoznat" : days(a.days_listed)}</td>
                    <td>
                      {dateBs(a.gone_at)}
                      <small>{GONE_BASIS_TEXT[a.gone_basis]}</small>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted-text">Još nijedan praćeni oglas za ove filtere nije nestao.</p>
        )}
      </section>
      <p className="page-footnote">
        <Link to="/brzo">← Šta se brzo prodaje</Link>
      </p>
    </>
  );
}

type ChartPoint = Point & { x: number };

function PriceChart({
  title,
  points,
  x,
  xLabel,
}: {
  title: string;
  points: Point[];
  x: "km" | "year";
  xLabel: string;
}) {
  // Years are whole numbers: spread same-year dots a little so they do not hide each other.
  const toChart = (p: Point, i: number): ChartPoint => ({
    ...p,
    x: x === "km" ? (p.km as number) : (p.year as number) + (((i * 7) % 9) - 4) * 0.05,
  });
  const active = points.filter((p) => p.state === "active").map(toChart);
  const gone = points.filter((p) => p.state === "gone").map(toChart);
  return (
    <figure className="surface-card chart-card">
      <figcaption>
        <h2>{title}</h2>
        <small>
          n = {active.length} aktivnih · {gone.length} nestalih (zadnja cijena)
        </small>
      </figcaption>
      {points.length === 0 ? (
        <p className="muted-text">Nema tačaka za ove filtere.</p>
      ) : (
        <div className="chart-box">
          <ResponsiveContainer width="100%" height="100%">
            <ScatterChart margin={{ top: 8, right: 12, bottom: 8, left: 4 }}>
              <CartesianGrid stroke="var(--border)" strokeDasharray="2 4" />
              <XAxis
                type="number"
                dataKey="x"
                name={xLabel}
                domain={["dataMin", "dataMax"]}
                tickFormatter={(v: number) => (x === "km" ? `${Math.round(v / 1000)}k` : String(Math.round(v)))}
                allowDecimals={x === "km"}
                tick={{ fill: "var(--text-secondary)", fontSize: 11 }}
                stroke="var(--border)"
              />
              <YAxis
                type="number"
                dataKey="price"
                name="cijena"
                width={44}
                tickFormatter={(v: number) => `${Math.round(v / 1000)}k`}
                tick={{ fill: "var(--text-secondary)", fontSize: 11 }}
                stroke="var(--border)"
              />
              <Tooltip cursor={{ stroke: "var(--text-muted)" }} content={<PointTip />} />
              <Legend
                iconSize={10}
                wrapperStyle={{ fontSize: 12, color: "var(--text-secondary)" }}
              />
              <Scatter name="aktivan (tražena cijena)" data={active} fill={ACTIVE} shape="circle" isAnimationActive={false} />
              <Scatter name="nestao (zadnja cijena)" data={gone} fill={GONE} shape="triangle" isAnimationActive={false} />
            </ScatterChart>
          </ResponsiveContainer>
        </div>
      )}
    </figure>
  );
}

function PointTip({ active, payload }: { active?: boolean; payload?: { payload: ChartPoint }[] }) {
  const p = active && payload?.length ? payload[0].payload : null;
  if (!p) return null;
  return (
    <div className="chart-tip">
      <strong>{km(p.price)}</strong>
      <span>
        {p.year ?? "godište ?"} · {kms(p.km)}
      </span>
      <small>{p.state === "active" ? "aktivan oglas" : "nestao · zadnja tražena cijena"}</small>
    </div>
  );
}
