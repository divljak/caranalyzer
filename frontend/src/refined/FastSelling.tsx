import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ArrowDown, ArrowUp, Ban, Hourglass, Zap } from "lucide-react";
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
  SPEED_LABELS_PAUSED,
  checkHref,
  dateBs,
  days,
  groupName,
  km,
  n0,
  panel,
  pct,
  signedPct,
  type Group,
  type Level,
  speedCaveats,
} from "./panel";

type SortKey =
  | "name"
  | "stock"
  | "gone_share_30d"
  | "median_days_on_market"
  | "price_median"
  | "n";

const COLUMNS: { key: SortKey; label: string; hint?: string }[] = [
  { key: "name", label: "Model" },
  { key: "stock", label: "Na lageru", hint: "Broj oglasa za cijeli model na OLX-u" },
  { key: "gone_share_30d", label: "% nestalo u 30 dana" },
  { key: "median_days_on_market", label: "Medijan dana na tržištu" },
  { key: "price_median", label: "Medijan cijene" },
  { key: "n", label: "n · pouzdanost" },
];

const LEVELS: [Level, string][] = [
  ["model", "Model"],
  ["band", "Model + godište"],
  ["engine", "Model + godište + motor"],
];

function value(g: Group, key: SortKey): number | string | null {
  if (key === "name") return `${g.label} ${g.band ?? ""} ${g.engine ?? ""}`;
  return g[key];
}

function sortGroups(items: Group[], key: SortKey, asc: boolean) {
  return [...items].sort((a, b) => {
    const x = value(a, key),
      y = value(b, key);
    if (x == null && y == null) return 0;
    if (x == null) return 1; // unknown values always last
    if (y == null) return -1;
    const order =
      typeof x === "string" ? x.localeCompare(String(y), "bs") : x - (y as number);
    return asc ? order : -order;
  });
}

export default function FastSelling() {
  const [level, setLevel] = useState<Level>("engine");
  const [sort, setSort] = useState<{ key: SortKey; asc: boolean }>({
    key: "median_days_on_market",
    asc: true,
  });
  const query = useQuery({
    queryKey: ["panel-overview", level],
    queryFn: () => panel.overview(level),
    retry: false,
  });
  const d = query.data;
  // With the labels paused there is no separate avoid list: its groups stay in the one table.
  const ranked = useMemo(
    () =>
      sortGroups(
        [...(d?.ranked ?? []), ...(SPEED_LABELS_PAUSED ? (d?.avoid ?? []) : [])],
        sort.key,
        sort.asc,
      ),
    [d, sort],
  );
  const clickSort = (key: SortKey) =>
    setSort((s) =>
      s.key === key
        ? { key, asc: !s.asc }
        : { key, asc: ["name", "median_days_on_market", "price_median"].includes(key) },
    );
  return (
    <>
      <PanelHeader
        title="Šta se brzo prodaje"
        thresholds={d?.thresholds}
        meta={
          <>
            <span>Tražene cijene u KM</span>
            <span className="meta-dot">·</span>
            {d
              ? `${d.panel_days} ${d.panel_days === 1 ? "dan" : "dana"} praćenja · ${d.models_observed} od ${d.models_tracked} modela · zadnje ${dateBs(d.last_observed_on)}`
              : "praćenje modela na OLX-u"}
          </>
        }
      />
      <Caveats
        items={speedCaveats(
          d?.caveats ?? [
            "Nestao oglas ≠ potvrđena prodaja.",
            "Cijene su tražene, ne prodajne.",
          ],
        )}
      />
      <div className="level-switch" role="group" aria-label="Grupisanje">
        {LEVELS.map(([value, label]) => (
          <button
            key={value}
            className={level === value ? "active" : ""}
            aria-pressed={level === value}
            onClick={() => setLevel(value)}
          >
            {label}
          </button>
        ))}
      </div>
      <QueryState query={query} label="podatke panela" />
      {d && !d.ready && (
        <StateCard title={EMPTY_STATE}>
          <Hourglass size={22} />
          <p>
            Praćenje traje {d.panel_days} {d.panel_days === 1 ? "dan" : "dana"}.
            {SPEED_LABELS_PAUSED ? "Poredak" : "Oznaka „brzo / sporo“"} se prikazuje tek od{" "}
            {d.thresholds.min_panel_days} dana i {d.thresholds.min_gone}{" "}
            nestalih oglasa po grupi.
          </p>
          {!d.panel_installed && (
            <p>Tabele panela još nisu instalirane u bazi (migracija nije primijenjena).</p>
          )}
          {d.models_without_olx_filter > 0 && (
            <p>
              {d.models_without_olx_filter} od {d.models_tracked} modela još
              nema OLX filter i ne prati se.
            </p>
          )}
        </StateCard>
      )}
      {d && ranked.length > 0 && (
        <section
          className="surface-card panel-section"
          aria-label={SPEED_LABELS_PAUSED ? "Modeli" : "Poredak brzine"}
        >
          <div className="section-heading">
            <h2>
              <Zap size={18} />{" "}
              {SPEED_LABELS_PAUSED ? "Modeli" : "Poredak · najbrži prvi"}
            </h2>
            <span className="muted-text">{ranked.length} grupa</span>
          </div>
          <div className="panel-table-wrap" tabIndex={0} aria-label="Tabela, može se pomjerati lijevo-desno">
            <table className="panel-table">
              <thead>
                <tr>
                  {COLUMNS.map((c) => (
                    <th
                      key={c.key}
                      scope="col"
                      aria-sort={sort.key === c.key ? (sort.asc ? "ascending" : "descending") : "none"}
                    >
                      <button title={c.hint} onClick={() => clickSort(c.key)}>
                        {c.label}
                        {sort.key === c.key &&
                          (sort.asc ? <ArrowUp size={12} /> : <ArrowDown size={12} />)}
                      </button>
                    </th>
                  ))}
                  {!SPEED_LABELS_PAUSED && <th scope="col">Oznaka</th>}
                </tr>
              </thead>
              <tbody>
                {ranked.map((g) => (
                  <GroupRow key={`${g.model_key}|${g.band}|${g.engine}`} g={g} />
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      {d && !SPEED_LABELS_PAUSED && d.avoid.length > 0 && (
        <section className="surface-card panel-section avoid-section" aria-label="Izbjegavaj">
          <div className="section-heading">
            <h2>
              <Ban size={18} /> Izbjegavaj
            </h2>
            <span className="muted-text">
              sporo + zaliha raste + cijene padaju
            </span>
          </div>
          <ul className="avoid-list">
            {d.avoid.map((g) => (
              <li key={`${g.model_key}|${g.band}|${g.engine}`}>
                <Link to={checkHref(g)}>{groupName(g)}</Link>
                <span>
                  medijan {days(g.median_days_on_market)} · {pct(g.gone_share_30d)} nestalo u 30
                  dana · zaliha {signedPct(g.stock_change_30d)} u 30 dana · spuštanje{" "}
                  {g.avg_drop_pct == null ? "—" : `${g.avg_drop_pct} %`} ({pct(g.price_cut_share)} oglasa)
                </span>
                <Reliability n={g.n} confidence={g.confidence} />
              </li>
            ))}
          </ul>
        </section>
      )}
      {d && d.collecting.length > 0 && (
        <details className="surface-card panel-section collecting" open={!d.ready}>
          <summary>
            <Hourglass size={16} /> Još se skupljaju podaci · {d.collecting.length} grupa{" "}
            {SPEED_LABELS_PAUSED ? "s premalo podataka" : "bez oznake"}
          </summary>
          <div className="panel-table-wrap" tabIndex={0} aria-label="Tabela, može se pomjerati lijevo-desno">
            <table className="panel-table compact">
              <thead>
                <tr>
                  <th scope="col">Model</th>
                  <th scope="col">Na lageru</th>
                  <th scope="col">Nestalo</th>
                  <th scope="col">Medijan cijene</th>
                  <th scope="col">n · pouzdanost</th>
                </tr>
              </thead>
              <tbody>
                {d.collecting.slice(0, 80).map((g) => (
                  <tr key={`${g.model_key}|${g.band}|${g.engine}`}>
                    <th scope="row">
                      <Link to={checkHref(g)}>{g.label}</Link>
                      <small>{[g.band, g.engine].filter(Boolean).join(" · ")}</small>
                    </th>
                    <td>{n0(g.stock)}</td>
                    <td>
                      {g.n_gone} od potrebnih {d.thresholds.min_gone}
                    </td>
                    <td>{km(g.price_median)}</td>
                    <td>
                      <Reliability n={g.n} confidence={g.confidence} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {d.collecting.length > 80 && (
            <p className="muted-text">Prikazano 80 od {d.collecting.length} grupa (najviše podataka prvo).</p>
          )}
        </details>
      )}
    </>
  );
}

function GroupRow({ g }: { g: Group }) {
  return (
    <tr className={SPEED_LABELS_PAUSED ? undefined : `speed-row-${g.speed}`}>
      <th scope="row">
        <Link to={checkHref(g)}>{g.label}</Link>
        <small>{[g.band, g.engine].filter(Boolean).join(" · ")}</small>
      </th>
      <td>
        <span className="num">{n0(g.stock)}</span>
        <TrendArrow trend={g.stock_trend} change={g.stock_change_30d ?? g.stock_change_7d} />
      </td>
      <td>
        <span className="num">{pct(g.gone_share_30d)}</span>
        <small>{g.gone_share_30d == null ? `ishod poznat za ${g.n_30d}` : `od ${g.n_30d}`}</small>
      </td>
      <td>
        <span className="num">{days(g.median_days_on_market)}</span>
        <small>{g.n_gone} nestalo</small>
      </td>
      <td>
        <span className="num">{km(g.price_median)}</span>
        <small>
          {g.price_p25 != null ? `${n0(g.price_p25)}–${n0(g.price_p75)}` : "nema aktivnih"} · n ={" "}
          {g.n_active_priced}
        </small>
      </td>
      <td>
        <Reliability n={g.n} confidence={g.confidence} />
      </td>
      {!SPEED_LABELS_PAUSED && (
        <td>
          <SpeedBadge speed={g.speed} />
        </td>
      )}
    </tr>
  );
}
