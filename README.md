# Time Atlas bulk upload

`ta_upload.py` uploads a local folder tree to the files of a Time Atlas team. Subfolders become folders in the team's files. A new run skips the files the server already has, so an interrupted upload continues where it stopped.

By default it uploads images. With `--extensions` it can also upload other file types that Time Atlas accepts, such as 3D models.

## Requirements

- Python 3.10 or later and the `httpx` package. The script declares both in its header ([inline script metadata](https://packaging.python.org/en/latest/specifications/inline-script-metadata/)), so the tools below install them on first use.
- A Time Atlas account that is a member of the team, with access to the workspace.
- An API token with write access. Create it in Time Atlas under your account settings.
- The team UUID.

Run the script in one of these ways:

| Tool | Command |
| --- | --- |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | `uv run ta_upload.py ...` |
| [pipx](https://pipx.pypa.io/) 1.4 or later | `pipx run ta_upload.py ...` |
| Python and pip | `python3 -m venv .venv && .venv/bin/pip install httpx` once, then `.venv/bin/python ta_upload.py ...` |

The examples below use `uv run`. Replace it with the command of your choice.

## Usage

Put the settings and the token in a file that only you can read, for example `upload.env`:

```bash
umask 077 && cat > upload.env <<'END'
TIME_ATLAS_LOCAL_FOLDER=/data/images
TIME_ATLAS_API=https://api.timeatlas.eu/v1
TIME_ATLAS_TEAM=<team-uuid>
TIME_ATLAS_TEAM_FOLDER=collections/maps
TIME_ATLAS_TOKEN=<token>
END
```

`TIME_ATLAS_LOCAL_FOLDER` is the folder to upload and `TIME_ATLAS_TEAM_FOLDER` the folder of the team that receives it. [Options](#options) lists all settings.

Check what would be uploaded:

```bash
uv run ta_upload.py --env-file upload.env --dry-run
```

The dry run lists the files, their size distribution, and the files it would skip. Add `--limit 20` to a real run to try a few files first. Then start the full upload in `tmux` or `screen`, so it keeps running after you log out:

```bash
tmux new -s upload
uv run ta_upload.py --env-file upload.env --quiet
```

Detach with `Ctrl-b d` and reattach with `tmux attach -t upload`. When the run ends, run the same command again until it reports no failed files. At the end of the transfer, run it once with `--verify`.

By default, 2 files upload at a time, which suits a slow or shared connection. On a fast connection, start with `--concurrency 4` and watch the rate in the progress line. Raise it while the total rate still grows; more than 8 rarely helps.

Without a settings file, give everything on the command line:

```bash
uv run ta_upload.py /data/images --api https://api.timeatlas.eu/v1 --team <team-uuid> \
  --token-file ~/.time-atlas-token --team-folder collections/maps
```

## Behaviour

- Uploaded extensions are jpg, jpeg, png, tif, tiff and jp2 by default. Another list can be given with `--extensions`, for example `--extensions glb,laz` for 3D models and point clouds. A file type the server does not accept is reported as `rejected`. Hidden files and folders are left out, including the `._` files of macOS.
- Files over 500 MiB are skipped, because the server refuses them.
- A file is considered uploaded when the server has a file with the same name and size in the same folder. A file whose name exists with another size is reported as `conflict` and left alone.
- `--verify` also compares the SHA-256 checksum of those files, which reads them all from disk again. Run it once at the end of a transfer, or after a `mismatch`. A file with the same name and size but another checksum is reported as `conflict`. When the folder also has other files with the same name, such as a second copy or an older version, the file is reported as `duplicate` with the UUIDs of the other files, so they can be deleted.
- Folders and files that cannot be read are reported as `unreadable`, so a run never ends as complete while part of the source was left out.
- Every upload is checked against the server's answer: name, size and SHA-256 checksum.
- When the server answers 429 (too many uploads), all uploads pause for the time the server asks.
- When the connection fails before or while the file is sent, or the server answers 408, the upload is retried up to 5 times with growing pauses. After a failure while sending, the script first checks that the server does not have the file. In rare cases the server stores the file only after this check, which leaves a second copy. `--verify` reports it as `duplicate`.
- When an upload ends without an answer after the file was sent, or with another server error, the server may have stored the file or may still be storing it. The script waits 30 seconds and looks for it. If the file is not there yet, it is reported as `failed` and not sent again, so the server never gets it twice. The next run checks again, so run the command again until it reports no failed files.
- An unexpected error with one file is reported as `failed` for that file, and the other uploads go on.
- Ctrl-C lets the uploads in progress finish and then stops. A second Ctrl-C stops at once. The next run checks which files reached the server.

## Output

A progress line every 30 seconds shows the files done, the bytes sent including the uploads still running, the average and recent rate, and an estimated time left. Failed attempts do not count toward the rate. The line also shows the number of retries and any pause for the rate limit. Each run writes a JSON lines log, `logs/upload-log-<time>.jsonl` by default, with one line per file:

| Status | Meaning |
| --- | --- |
| `uploaded` | stored and verified |
| `exists` | already on the server, skipped |
| `conflict` | the server has this name with another size, or with another checksum under `--verify`, skipped |
| `duplicate` | under `--verify`, the folder has other files with this name; see `error` for their UUIDs |
| `too_large` | over the size limit, skipped |
| `unreadable` | a folder or file that cannot be read, skipped |
| `rejected` | refused by the server, see `error` |
| `mismatch` | stored, but the server's name, size or checksum differs |
| `failed` | still failing after all retries |
| `fatal` | the token or the team access was refused, so the run stopped |

The last line of the log holds a summary with the rates and the per-file durations. The exit code is 0 when every file is uploaded or already on the server. It is 1 when some files have one of the statuses `conflict`, `duplicate`, `too_large`, `unreadable`, `rejected`, `mismatch`, `failed` or `fatal`, 2 for a configuration error, and 130 when the run was stopped.

## Options

A setting can be given as an option on the command line, as an environment variable, or in the file given with `--env-file`. The command line wins over the environment, which wins over the file. Only the variables in these tables are accepted in the file.

Each run first prints the settings it uses and where each one came from. A variable left in the shell from an earlier run wins over the file, so check this line before a long upload:

```
Settings: team <team-uuid> (environment), team folder collections/maps (upload.env), local folder /data/images (upload.env), API https://api.timeatlas.eu/v1 (upload.env), token (upload.env)
```

### Where to upload

| Option | Setting | Default | Use |
| --- | --- | --- | --- |
| first argument | `TIME_ATLAS_LOCAL_FOLDER` | required | The local folder to upload. Its subfolders become folders in the team's files. |
| `--api URL` | `TIME_ATLAS_API` | required | The API base URL, for example `https://api.timeatlas.eu/v1`. |
| `--team UUID` | `TIME_ATLAS_TEAM` | required | The team that receives the files. |
| `--team-folder PATH` | `TIME_ATLAS_TEAM_FOLDER` | the team's top folder | The team folder that receives the tree, for example `collections/maps`. |
| `--token-file FILE` | `TIME_ATLAS_TOKEN` | required | The file that holds the API token. The setting holds the token itself. |
| `--env-file FILE` | | none | A file with settings, one `KEY=VALUE` per line. |

### What to upload

| Option | Default | Use |
| --- | --- | --- |
| `--extensions LIST` | `jpg,jpeg,png,tif,tiff,jp2` | The file extensions to upload, separated by commas. |
| `--max-bytes N` | 500 MiB | Larger files are skipped and reported as `too_large`. The server refuses files over 500 MiB. |
| `--limit N` | none | Uploads at most N files, to try a few first. |

### Speed and retries

| Option | Default | Use |
| --- | --- | --- |
| `--concurrency N` | 2 | The number of parallel uploads. See [Usage](#usage) for how to choose it. |
| `--retries N` | 5 | The retries per file after a network or server error. |
| `--timeout SECONDS` | 900 | An upload that makes no progress for this long is given up. |
| `--max-rate MB` | none | Limits the speed of each upload in MB/s, to simulate a slow link. |

### Checks

| Option | Use |
| --- | --- |
| `--dry-run` | Lists the files, their size distribution and the files it would skip, then stops. |
| `--verify` | Also compares the checksum of the files the server already has. See [Behaviour](#behaviour). |
| `--no-skip` | Uploads files that the server already has, to measure the speed again with the same files. Use a new `--team-folder` for each test run. |

### Output

| Option | Setting | Default | Use |
| --- | --- | --- | --- |
| `--log-folder FOLDER` | `TIME_ATLAS_LOG_FOLDER` | `logs` | The folder for the logs, one file per run. It is created if missing. |
| `--progress-interval SECONDS` | | 30 | The time between progress lines. |
| `--quiet` | | off | Prints no line per uploaded file. Progress lines and problems are still printed. |

## Test runs

A test folder can be deleted with all its files:

```bash
curl -X DELETE "https://<api>/v1/teams/<team-uuid>/files" \
  -H "Authorization: Bearer <token>" -H "Accept: application/json" \
  -H "Content-Type: application/json" -d '{"folder_prefix": "perf/run-1"}'
```

## Test data

`tools/make_test_images.py` generates images of a given format and size. The same arguments always give the same images, so a test can be repeated without keeping the files. Uncompressed TIFF sizes are within 0.01% of the target and other formats within a few percent. Each run prints the size of each file. The script runs in the same ways as `ta_upload.py` and needs the `pillow` package.

```bash
# three scanned map sheets of about 280 MB
uv run tools/make_test_images.py test-data/sheets --format tif --size 280MB --count 3
# just under and over the 500 MiB server limit
uv run tools/make_test_images.py test-data/limit --format tif --size 499MiB --name under
uv run tools/make_test_images.py test-data/limit --format tif --size 510MiB --name over
# many small files, to test the upload rate limit
uv run tools/make_test_images.py test-data/many --format jpg --pixels 640x480 --count 3000
```

The formats are `tif` (uncompressed), `tif-lzw`, `jpg`, `jp2` and `png`. JPEG 2000 is slow to write: about a minute for a 10000 x 8000 image.

## Tests

The tests run the script against an in-memory API and cover lost responses, failed checks, checksum conflicts, unreadable folders and unexpected errors:

```bash
uv run --with httpx python -m unittest discover tests
```
