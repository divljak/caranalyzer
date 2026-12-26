/** The brand overview is a view of /brzo; /pregled redirects here. */
export const BRANDS_HREF = "/brzo?prikaz=marke";
export const showsBrands = (params: URLSearchParams) =>
  params.get("prikaz") === "marke";
