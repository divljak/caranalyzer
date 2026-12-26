import { Link, useSearchParams } from "react-router-dom";
import BrandOverview from "./BrandOverview";
import FastSelling from "./FastSelling";
import { BRANDS_HREF, showsBrands } from "./views";

/** /brzo: the tracked models, or (?prikaz=marke) the weekly stock of every brand. */
export default function Brzo() {
  const [params] = useSearchParams();
  const brands = showsBrands(params);
  const views = [
    ["/brzo", "Praćeni modeli", !brands],
    [BRANDS_HREF, "Pregled marki", brands],
  ] as const;
  return (
    <>
      <nav className="level-switch" aria-label="Prikaz">
        {views.map(([to, label, active]) => (
          <Link
            key={to}
            to={to}
            className={active ? "active" : ""}
            aria-current={active ? "page" : undefined}
          >
            {label}
          </Link>
        ))}
      </nav>
      {brands ? <BrandOverview /> : <FastSelling />}
    </>
  );
}
