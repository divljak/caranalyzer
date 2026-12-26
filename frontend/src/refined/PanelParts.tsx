import type { ReactNode } from "react";
import { ArrowDownRight, ArrowRight, ArrowUpRight, Info, TriangleAlert } from "lucide-react";
import {
  SPEED_LABELS_PAUSED,
  SPEED_TEXT,
  TREND_TEXT,
  pct,
  signedPct,
  type Confidence,
  type Speed,
  type Thresholds,
  type Trend,
} from "./panel";

export function PanelHeader({
  title,
  meta,
  thresholds,
}: {
  title: string;
  meta: ReactNode;
  thresholds?: Thresholds;
}) {
  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
        <p className="meta">{meta}</p>
      </div>
      <details className="about-data">
        <summary>
          <Info size={16} />
          Kako se računa
          <span className="disclosure-chevron" />
        </summary>
        <div className="disclosure-body">
          <p>
            Svaki dan pratimo prvu stranu oglasa za svaki model (najnoviji
            prvi) i OLX-ov broj „N oglasa“. Isti oglasi se prate dok ne nestanu.
          </p>
          <p>
            <strong>Nestao</strong> znači da oglasa više nema na OLX-u
            (provjereno na stranici oglasa, čeka potvrdu, ili je ispao s prve
            strane iako su stariji oglasi ostali). To nije potvrđena prodaja.
          </p>
          {thresholds && (
            <ul>
              {!SPEED_LABELS_PAUSED && (
                <>
                <li>
                  Oznaka tek od {thresholds.min_panel_days} dana praćenja i{" "}
                  {thresholds.min_gone} nestalih oglasa; „pouzdano“ od{" "}
                  {thresholds.reliable_gone} nestalih i{" "}
                  {thresholds.reliable_panel_days} dana.
                </li>
                <li>
                  Brzo: medijan ≤ {thresholds.fast_max_days} dana (i ≥{" "}
                  {pct(thresholds.fast_min_share_30d)} nestalo u 30 dana, kad je
                  poznato).
                </li>
                <li>
                  Sporo: medijan &gt; {thresholds.slow_min_days} dana ili &lt;{" "}
                  {pct(thresholds.slow_max_share_30d)} nestalo u 30 dana.
                </li>
                <li>
                  Izbjegavaj: sporo + zaliha raste ≥{" "}
                  {pct(thresholds.avoid_stock_rise)} u 30 dana + cijene padaju
                  (prosječno ≥ {thresholds.avoid_avg_drop_pct} % ili ≥{" "}
                  {pct(thresholds.avoid_cut_share)} oglasa spustilo cijenu).
                </li>
                </>
              )}
              <li>
                % nestalo u 30 dana tek kad je ishod poznat za ≥{" "}
                {thresholds.min_30d_cohort} oglasa. Cijene: oglasi viđeni u
                zadnjih {thresholds.active_days} dana.
              </li>
            </ul>
          )}
          <p>
            Medijan dana se računa samo za oglase kojima znamo početak. Rano u
            praćenju čita se prekratko (samo brzi oglasi su stigli nestati).
          </p>
        </div>
      </details>
    </header>
  );
}

export function Caveats({ items }: { items: string[] }) {
  return (
    <div className="panel-caveats" role="note">
      <TriangleAlert size={16} />
      <ul>
        {items.map((c) => (
          <li key={c}>{c}</li>
        ))}
      </ul>
    </div>
  );
}

export function SpeedBadge({ speed }: { speed: Speed | null }) {
  if (SPEED_LABELS_PAUSED) return null;
  if (!speed) return <span className="speed-badge speed-none">bez oznake</span>;
  return <span className={`speed-badge speed-${speed}`}>{SPEED_TEXT[speed]}</span>;
}

export function Reliability({ n, confidence }: { n: number; confidence: Confidence }) {
  return (
    <span className={`reliability rel-${confidence === "pouzdano" ? "ok" : confidence === "okvirno" ? "rough" : "none"}`}>
      <strong>n = {n}</strong>
      <small>{confidence}</small>
    </span>
  );
}

export function TrendArrow({ trend, change }: { trend: Trend; change: number | null }) {
  if (!trend) return <small className="muted-text">trend tek nakon 7 dana</small>;
  const Icon = trend === "up" ? ArrowUpRight : trend === "down" ? ArrowDownRight : ArrowRight;
  return (
    <span className={`trend trend-${trend}`} title={`Zaliha ${TREND_TEXT[trend]}`}>
      <Icon size={14} aria-hidden />
      <span className="sr-only">{TREND_TEXT[trend]}</span>
      {signedPct(change)}
    </span>
  );
}

