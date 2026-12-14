/** Prefix a site path with the configured base (e.g. /prabhudb/). */
export function u(path: string): string {
	const base = import.meta.env.BASE_URL.replace(/\/$/, '');
	return base + (path.startsWith('/') ? path : '/' + path);
}
