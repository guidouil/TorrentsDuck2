import { constants } from 'node:fs';
import { lstat, open, readdir } from 'node:fs/promises';
import type { FileHandle } from 'node:fs/promises';
import path from 'node:path';
import { PassThrough, Readable, Writable } from 'node:stream';
import { error } from '@sveltejs/kit';
import { ZipWriter } from '@zip.js/zip.js';
import { resolveFile } from './files.js';
import type { Space } from './files.js';

const { O_RDONLY, O_NOFOLLOW, O_DIRECTORY, O_NONBLOCK } = constants;
// Darwin's O_NOFOLLOW_ANY checks the parent components as well as the leaf.
const O_NOFOLLOW_ANY = 0x20000000;
const readFlags = O_RDONLY | O_NONBLOCK | (process.platform === 'darwin' ? O_NOFOLLOW_ANY : O_NOFOLLOW);

function directoryPath(directory: FileHandle, absolute: string) {
	// On Linux, resolve each child from a pinned directory even if a parent is renamed.
	return process.platform === 'linux' ? `/proc/self/fd/${directory.fd}` : absolute;
}

async function openDirectory(root: string, parts: string[]): Promise<FileHandle> {
	let directory = await open(root, readFlags | O_DIRECTORY);
	let absolute = root;
	try {
		for (const part of parts) {
			const child = await open(path.join(directoryPath(directory, absolute), part), readFlags | O_DIRECTORY);
			await directory.close();
			directory = child;
			absolute = path.join(absolute, part);
		}
		return directory;
	} catch (cause) {
		await directory.close();
		throw cause;
	}
}

async function addDirectory(zip: ZipWriter<unknown>, directory: FileHandle, absolute: string, entry: string, signal: AbortSignal) {
	signal.throwIfAborted();
	await zip.add(`${entry}/`, undefined, { lastModDate: (await directory.stat()).mtime });
	const base = directoryPath(directory, absolute);
	for (const child of await readdir(base, { withFileTypes: true })) {
		signal.throwIfAborted();
		if (child.name.startsWith('.duck-upload-') || /[\u0000-\u001f\u007f\\]/.test(child.name)) continue;
		if (!child.isDirectory() && !child.isFile()) continue;
		const childEntry = `${entry}/${child.name}`;
		await using handle = await open(path.join(base, child.name), readFlags | (child.isDirectory() ? O_DIRECTORY : 0));
		if (child.isDirectory()) {
			await addDirectory(zip, handle, path.join(absolute, child.name), childEntry, signal);
		} else {
			const stat = await handle.stat();
			if (!stat.isFile()) throw new Error('Le contenu du dossier a changé.');
			const source = stat.size ? handle.createReadStream({ end: stat.size - 1, autoClose: false, signal }) : undefined;
			try {
				const input = source && Readable.toWeb(source, { strategy: { highWaterMark: 1 } }) as ReadableStream;
				const archived = await zip.add(childEntry, input, {
					lastModDate: stat.mtime, uncompressedSize: stat.size
				});
				if (archived.uncompressedSize !== stat.size) throw new Error('Le contenu du dossier a changé.');
			} finally {
				source?.destroy();
			}
		}
	}
}

export async function archiveResponse(space: Space, requested: string, head: boolean) {
	const folder = await resolveFile(space, requested);
	const parts = folder.relative.split('/').filter(Boolean);
	const name = parts.at(-1);
	if (!name || !((await lstat(folder.absolute)).isDirectory())) error(400, 'Dossier requis.');
	if (parts.some((part) => part.startsWith('.duck-upload-'))) error(404, 'Dossier introuvable.');
	if (/^[a-z]:/i.test(name)) error(400, 'Nom de dossier incompatible avec une archive ZIP.');
	if (process.platform !== 'linux' && process.platform !== 'darwin') error(503, 'Archives disponibles sur Linux et macOS.');
	const encodedName = encodeURIComponent(`${name}.zip`).replace(/['()*]/g, (char) => `%${char.charCodeAt(0).toString(16).toUpperCase()}`);
	const headers = {
		'content-type': 'application/zip',
		'content-disposition': `attachment; filename*=UTF-8''${encodedName}`,
		'cache-control': 'private, no-store',
		'x-content-type-options': 'nosniff'
	};
	if (head) return new Response(null, { headers });

	const directory = await openDirectory(folder.root, parts);
	const output = new PassThrough();
	const body = Readable.toWeb(output, { strategy: { highWaterMark: 1 } }) as ReadableStream;
	const abort = new AbortController();
	output.once('close', () => abort.abort());
	const zip = new ZipWriter(Writable.toWeb(output), { level: 0, useWebWorkers: false, signal: abort.signal });
	void (async () => {
		try {
			await using root = directory;
			await addDirectory(zip, root, folder.absolute, name, abort.signal);
			await zip.close();
		} catch (cause) {
			output.destroy(cause instanceof Error ? cause : new Error('Création de l’archive interrompue.'));
		}
	})();
	return new Response(body, { headers });
}
