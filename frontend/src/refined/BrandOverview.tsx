import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  ArrowDownRight,
  ArrowRight,
  ArrowUpRight,
  Hourglass,
  Info,
  Search,
} from "lucide-react";
import { QueryState, StateCard } from "./shared";
import { Caveats } from "./PanelParts";
import {
  dateBs,
  n0,
  panel,
  signedInt,
  signedPct1,
  type BrandItem,
} from "./panel";

type Sort = "total" | "up" | "down";

const SORTS: [Sort, string][] = [
  ["total", "Najviše oglasa"],
  ["up", "Najveći rast"],
  ["down", "Najveći pad"],
];

// "Škoda" must be found with "skoda": compare without diacritics and case.
const fold = (v: string) =>
  v
    .normalize("NFD")
    .replace(/[̀-ͯ]/g, "")
    .replace(/đ/g, "d")
    .toLowerCase();

function order(items: BrandItem[], sort: Sort): BrandItem[] {
  const byTotal = (a: BrandItem, b: BrandItem) =>
    b.total - a.total || a.name.localeCompare(b.name, "bs");
  if (sort === "total") return [...items].sort(byTotal);
  return [...items].sort((a, b) => {
    // Brands without a previous week have no change: always last.
    if (a.change == null && b.change == null) return byTotal(a, b);
    if (a.change == null) return 1;
    if (b.change == null) return -1;
    return (sort === "up" ? b.change - a.change : a.change - b.change) || byTotal(a, b);
  });
}

function Change({ b }: { b: Pick<BrandItem, "change" | "change_pct" | "previous_on"> }) {
  if (b.change == null)
    return <span className="muted-text">nema prethodne sedmice</span>;
  const trend = b.change > 0 ? "up" : b.change < 0 ? "down" : "flat";
  const Icon = trend === "up" ? ArrowUpRight : trend === "down" ? ArrowDownRight : ArrowRight;
  return (
    <span
      className={`trend trend-${trend}`}
      title={`U odnosu na ${dateBs(b.previous_on)}`}
    >
      <Icon size={14} aria-hidden />
      {signedInt(b.change)}
      <small>{b.change_pct == null ? "" : signedPct1(b.change_pct)}</small>
    </span>
  );
}

export default function BrandOverview() {
  const [filter, setFilter] = useState("");
  const [sort, setSort] = useState<Sort>("total");
  const query = useQuery({
    queryKey: ["panel-brands"],
    queryFn: panel.brands,
    retry: false,
  });
  const d = query.data;
  const shown = useMemo(() => {
    const needle = fold(filter.trim());
    const all = order(d?.brands ?? [], sort);
    return needle ? all.filter((b) => fold(b.name).includes(needle)) : all;
  }, [d, filter, sort]);
  const max = Math.max(1, ...(d?.brands ?? []).map((b) => b.total));
  const cmp = d?.summary.comparable;
  return (
    <>
      <header className="page-header">
        <div>
          <h1>Pregled marki</h1>
          <p className="meta" lang="bs">
            <span>Aktivni oglasi automobila na OLX-u</span>
            <span className="meta-dot">·</span>
            {d?.observed_on
              ? `stanje na dan ${dateBs(d.observed_on)} · ${d.summary.brands} marki`
              : "sedmična provjera svih marki"}
          </p>
        </div>
        <details className="about-data">
          <summary>
            <Info size={16} />
            Kako se računa
            <span className="disclosure-chevron" />
          </summary>
          <div className="disclosure-body" lang="bs">
            <p>
              Jednom sedmično čitamo OLX-ov broj „N oglasa“ za svaku marku
              (kategorija Automobili). To je broj aktivnih oglasa u trenutku
              provjere.
            </p>
            <p>
              Promjena je razlika u odnosu na provjeru otprilike sedmicu ranije.
              Ako nema provjere iz te sedmice, promjena se ne prikazuje.
            </p>
            <p>
              Broj oglasa ne govori koliko se oglasi brzo prodaju. Za to
              pogledaj „Šta se brzo prodaje“ (samo praćeni modeli).
            </p>
          </div>
        </details>
      </header>
      <Caveats items={[d?.caveat ?? "Broj oglasa po marki; ne govori koliko se brzo prodaju."]} />
      <QueryState query={query} label="pregled marki" />
      {d && d.brands.length === 0 && (
        <StateCard title={d.empty_state}>
          <Hourglass size={22} />
          {!d.installed && (
            <p>Tabele još nisu instalirane u bazi (migracija nije primijenjena).</p>
          )}
        </StateCard>
      )}
      {d && d.brands.length > 0 && (
        <section className="surface-card panel-section brand-overview" aria-label="Marke po broju oglasa">
          <div className="brand-summary" lang="bs">
            <div>
              <strong className="num">{n0(d.summary.total_ads)}</strong>
              <small>oglasa, zbir svih marki</small>
            </div>
            <div>
              {cmp ? (
                <>
                  <strong className="num">
                    {signedInt(cmp.change)}
                    {cmp.change_pct != null && <small> {signedPct1(cmp.change_pct)}</small>}
                  </strong>
                  <small>
                    od {dateBs(d.previous_on)} ({cmp.brands} marki)
                  </small>
                </>
              ) : (
                <>
                  <strong>—</strong>
                  <small>nema prethodne sedmice za poređenje</small>
                </>
              )}
            </div>
          </div>
          <div className="brand-tools">
            <label className="brand-search">
              <span className="sr-only">Traži marku</span>
              <Search size={16} aria-hidden />
              <input
                type="search"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Traži marku"
                autoComplete="off"
                autoCorrect="off"
                spellCheck={false}
              />
            </label>
            <div className="level-switch" role="group" aria-label="Redoslijed">
              {SORTS.map(([value, label]) => (
                <button
                  key={value}
                  className={sort === value ? "active" : ""}
                  aria-pressed={sort === value}
                  onClick={() => setSort(value)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
          <div className="section-heading">
            <span className="muted-text" aria-live="polite">
              {shown.length === d.brands.length
                ? `${d.brands.length} marki`
                : `${shown.length} od ${d.brands.length} marki`}
            </span>
          </div>
          {shown.length === 0 ? (
            <p className="muted-text" lang="bs">Nema marke koja odgovara pretrazi.</p>
          ) : (
            <ol className="brand-list">
              {shown.map((b) => (
                <li key={b.brand_id}>
                  <div className="brand-main">
                    <strong>{b.name}</strong>
                    {b.models.length > 0 && (
                      <span className="brand-models" lang="bs">
                        {b.models.map((m) => (
                          <Link key={m.key} to={`/provjeri/${encodeURIComponent(m.key)}`}>
                            {m.label}
                          </Link>
                        ))}
                      </span>
                    )}
                    {b.observed_on !== d.observed_on && (
                      <small className="muted-text">stanje na dan {dateBs(b.observed_on)}</small>
                    )}
                  </div>
                  <div className="brand-figures">
                    <span className="num brand-total">{n0(b.total)}</span>
                    <Change b={b} />
                  </div>
                  <span
                    className="brand-bar"
                    style={{ width: `${Math.max(1, (b.total / max) * 100)}%` }}
                    aria-hidden
                  />
                </li>
              ))}
            </ol>
          )}
        </section>
      )}
    </>
  );
}
