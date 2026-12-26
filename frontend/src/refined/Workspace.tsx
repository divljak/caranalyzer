import { lazy, Suspense, useEffect, useState } from "react";
import {
  BrowserRouter,
  Link,
  Navigate,
  NavLink,
  Route,
  Routes,
  useLocation,
  useSearchParams,
} from "react-router-dom";
import { CarFront, Menu, Search, X, Zap } from "lucide-react";
import { StateCard } from "./shared";
import Brzo from "./Brzo";
import { BRANDS_HREF, showsBrands } from "./views";
// Charts (recharts) load only when "Provjeri model" is opened.
const ModelCheck = lazy(() => import("./ModelCheck"));
import "./refined.css";

const NAV = [
  ["/brzo", "Šta se brzo prodaje", Zap],
  ["/provjeri", "Provjeri model", Search],
] as const;

// Addresses of the removed pages: bookmarks and the bot's website button still use them.
const REDIRECTS = [
  ["/", "/brzo"],
  ["/pregled", BRANDS_HREF],
  ["/market", "/brzo"],
  ["/compare", "/brzo"],
  ["/following", "/brzo"],
  ["/models/:make/:model", "/provjeri"],
] as const;

export default function Workspace() {
  return (
    <div className="refined-app">
      <BrowserRouter>
        <Layout />
      </BrowserRouter>
    </div>
  );
}

function Layout() {
  const location = useLocation();
  const [params] = useSearchParams();
  const [drawer, setDrawer] = useState(false);
  useEffect(() => {
    setDrawer(false);
  }, [location.key]);
  useEffect(() => {
    window.scrollTo({ top: 0 });
  }, [location.pathname]);
  const brands = location.pathname === "/brzo" && showsBrands(params);
  return (
    <div className="workspace">
      <div className="mobile-top">
        <div className="brand">
          <span className="brand-mark">
            <CarFront size={20} />
          </span>
          Car Analyzer
        </div>
        <button
          aria-label="Otvori ili zatvori meni"
          aria-expanded={drawer}
          onClick={() => setDrawer(!drawer)}
        >
          {drawer ? <X /> : <Menu />}
        </button>
      </div>
      <aside className={`floating-sidebar ${drawer ? "is-open" : ""}`}>
        <div className="brand">
          <span className="brand-mark">
            <CarFront size={20} />
          </span>
          <div>
            Car Analyzer<small>OLX.ba · Bosna</small>
          </div>
        </div>
        <nav aria-label="Glavni meni">
          {NAV.map(([path, label, Icon]) => (
            <NavLink
              key={path}
              to={path}
              className={({ isActive }) =>
                `nav-item ${isActive ? "active" : ""}`
              }
            >
              <Icon size={19} />
              {label}
            </NavLink>
          ))}
        </nav>
        {brands ? (
          <div className="saved-note">
            <h2>Pregled marki</h2>
            <p>
              Jednom sedmično: broj aktivnih oglasa za svaku marku u kategoriji
              Automobili.
            </p>
            <p className="muted">
              Broj oglasa ne govori koliko se brzo prodaju.
            </p>
          </div>
        ) : (
          <div className="saved-note">
            <h2>Praćenje modela</h2>
            <p>
              Svaki dan: prva strana oglasa i broj oglasa za svaki praćeni
              model. Oglasi se prate dok ne nestanu s OLX-a.
            </p>
            <p className="muted">
              Nestao oglas ≠ potvrđena prodaja. Cijene su tražene, ne prodajne.
              Uvijek gledaj n.
            </p>
          </div>
        )}
      </aside>
      <main className="main-column">
        <Routes>
          {REDIRECTS.map(([path, to]) => (
            <Route
              key={path}
              path={path}
              element={<Navigate to={to} replace />}
            />
          ))}
          <Route path="/brzo" element={<Brzo />} />
          {["/provjeri", "/provjeri/:modelKey"].map((path) => (
            <Route
              key={path}
              path={path}
              element={
                <Suspense fallback={<StateCard title="Učitavam…" loading />}>
                  <ModelCheck />
                </Suspense>
              }
            />
          ))}
          <Route
            path="*"
            element={
              <StateCard title="Stranica ne postoji">
                <Link className="primary" to="/brzo">
                  Šta se brzo prodaje
                </Link>
              </StateCard>
            }
          />
        </Routes>
      </main>
    </div>
  );
}
