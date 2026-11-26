import type { RequestHandler } from './$types';
import { archiveResponse } from '#lib/server/file-archive.js';
import { fileSpace } from '#lib/server/files.js';
import { requireMember } from '#lib/server/permissions.js';
import { rateLimit } from '#lib/server/rate-limit.js';

export const GET: RequestHandler = async (event) => {
	const user = await requireMember(event);
	const head = event.request.method === 'HEAD';
	if (!head) rateLimit(`archives:${user.id}`);
	return archiveResponse(fileSpace(event.url.searchParams.get('space') ?? 'downloads'), event.url.searchParams.get('path') ?? '', head);
};
export const HEAD = GET;
