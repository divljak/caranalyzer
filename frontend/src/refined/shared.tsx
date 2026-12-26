import type { ReactNode } from "react";
import { RefreshCw, TriangleAlert } from "lucide-react";

export function StateCard({
  title,
  children,
  loading = false,
  error = false,
  retry,
}: {
  title: string;
  children?: ReactNode;
  loading?: boolean;
  error?: boolean;
  retry?: () => void;
}) {
  return (
    <section
      className={`state-card ${error ? "state-error" : ""}`}
      role={error ? "alert" : loading ? "status" : undefined}
      aria-busy={loading}
    >
      {loading ? (
        <RefreshCw className="spin" size={24} />
      ) : error ? (
        <TriangleAlert size={24} />
      ) : null}
      <h2>{title}</h2>
      {children}
      {retry && (
        <button className="outline" onClick={retry}>
          <RefreshCw size={16} />
          Pokušaj ponovo
        </button>
      )}
    </section>
  );
}

/** `label` is the thing being loaded, in the accusative: "podatke panela". */
export function QueryState({
  query,
  label,
}: {
  query: {
    isPending: boolean;
    isError: boolean;
    error: Error | null;
    refetch: () => unknown;
  };
  label: string;
}) {
  if (query.isPending)
    return <StateCard title={`Učitavam ${label}…`} loading />;
  if (query.isError)
    return (
      <StateCard
        title={`Nije moguće učitati ${label}`}
        error
        retry={() => query.refetch()}
      >
        <p>{query.error?.message}</p>
      </StateCard>
    );
  return null;
}
