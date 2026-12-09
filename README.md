# Time Atlas bulk upload

`ta_upload.py` uploads a local folder to the files of a Time Atlas team. Subfolders become folders in the team's files. Files the server already has are skipped, so you can run the same command again after an interruption.

## Before you start

You need:

- [uv](https://docs.astral.sh/uv/getting-started/installation/). It installs Python and `httpx` on first use. [Other ways to run the script](#other-ways-to-run-the-script) need no uv.
- A Time Atlas account that is a member of the team and has access to the workspace.
- An API token with write access. Create it in Time Atlas under your account settings.
- The team UUID.

## Upload a folder

1. Put the settings in a file that only you can read, for example `upload.env`:

   ```bash
   umask 077 && cat > upload.env <<'END'
   TIME_ATLAS_LOCAL_FOLDER=/data/images
   TIME_ATLAS_API=https://api.timeatlas.eu/v1
   TIME_ATLAS_TEAM=<team-uuid>
   TIME_ATLAS_TEAM_FOLDER=collections/maps
   TIME_ATLAS_TOKEN=<token>
   END
   ```

   `TIME_ATLAS_LOCAL_FOLDER` is the folder on your computer. `TIME_ATLAS_TEAM_FOLDER` is the folder in the team's files that receives it.

2. Check what would be uploaded:

   ```bash
   uv run ta_upload.py --env-file upload.env --dry-run
   ```

3. Try a few files:

   ```bash
   uv run ta_upload.py --env-file upload.env --limit 20
   ```

4. Start the full upload in `tmux`, so it keeps running after you log out:

   ```bash
   tmux new -s upload
   uv run ta_upload.py --env-file upload.env --quiet
   ```

   Detach with `Ctrl-b d` and reattach with `tmux attach -t upload`.

5. When the run ends, run the same command again until it reports no failed files.

6. Run it once more with `--verify`. This compares checksums of everything on the server and reads all files from disk again.

By default the script uploads images (jpg, jpeg, png, tif, tiff, jp2). Use `--extensions` for other file types, for example `--extensions glb,laz` for 3D models and point clouds.

## Read the result

A progress line every 30 seconds shows the files done, the bytes sent, the rate and the estimated time left.

Each run writes a log to `logs/upload-log-<time>.jsonl` with one line per file and a summary on the last line. Each file gets one of these statuses:

| Status | Meaning | What to do |
| --- | --- | --- |
| `uploaded` | Stored and verified. | Nothing. |
| `exists` | Already on the server, skipped. | Nothing. |
| `failed` | Still failing after all retries. | Run the command again. |
| `conflict` | The server has a file with this name but another size or checksum. | Check which version is correct. |
| `duplicate` | Found by `--verify`: the folder has other files with this name. The `error` field lists their UUIDs. | Delete the extra copies. |
| `mismatch` | Stored, but the server reports another name, size or checksum. | Run again with `--verify`. |
| `rejected` | The server refused the file type. The `error` field says why. | Leave the file out. |
| `too_large` | Over 500 MiB, which the server refuses. | Leave the file out. |
| `unreadable` | A folder or file that cannot be read. | Fix the permissions and run again. |
| `fatal` | The token or the team access was refused. The run stopped. | Check the token and the team membership. |

The exit code is 0 when every file is `uploaded` or `exists`, 1 when some files have another status, 2 for a configuration error and 130 when the run was stopped.

## Speed

Two files upload at a time by default, which suits a slow or shared connection. On a fast connection, start with `--concurrency 4` and watch the rate in the progress line. Raise it while the rate still grows. More than 8 rarely helps.

## Settings

A setting can be given on the command line, as an environment variable or in the `--env-file`. The command line wins over the environment, which wins over the file. Each run first prints the settings it uses and where each one came from:

```
Settings: team <team-uuid> (environment), team folder collections/maps (upload.env), local folder /data/images (upload.env), API https://api.timeatlas.eu/v1 (upload.env), token (upload.env)
```

Check this line before a long upload. A variable left in the shell from an earlier run wins over the file.

| Option | Variable | Default | Use |
| --- | --- | --- | --- |
| first argument | `TIME_ATLAS_LOCAL_FOLDER` | required | The local folder to upload. |
| `--api URL` | `TIME_ATLAS_API` | required | The API base URL. |
| `--team UUID` | `TIME_ATLAS_TEAM` | required | The team that receives the files. |
| `--team-folder PATH` | `TIME_ATLAS_TEAM_FOLDER` | the team's top folder | The team folder that receives the tree. |
| `--token-file FILE` | `TIME_ATLAS_TOKEN` | required | A file that holds the token. The variable holds the token itself. |
| `--log-folder FOLDER` | `TIME_ATLAS_LOG_FOLDER` | `logs` | The folder for the logs. |
| `--env-file FILE` | | none | A file with the variables above, one `KEY=VALUE` per line. Other variables are refused. |

The other options have no variable:

| Option | Default | Use |
| --- | --- | --- |
| `--dry-run` | off | Lists the files, their size distribution and the files it would skip, then stops. |
| `--limit N` | none | Uploads at most N files, to try a few first. |
| `--verify` | off | Also compares the checksum of the files the server already has. |
| `--extensions LIST` | `jpg,jpeg,png,tif,tiff,jp2` | The file extensions to upload, separated by commas. |
| `--max-bytes N` | 500 MiB | Larger files are skipped and reported as `too_large`. |
| `--concurrency N` | 2 | The number of parallel uploads. See [Speed](#speed). |
| `--retries N` | 5 | The retries per file after a network or server error. |
| `--timeout SECONDS` | 900 | An upload that makes no progress for this long is given up. |
| `--quiet` | off | Prints no line per uploaded file. Progress lines and problems are still printed. |
| `--progress-interval SECONDS` | 30 | The time between progress lines. |
| `--no-skip`, `--max-rate MBPS` | | For speed tests, see [Development](#speed-tests). |

Without a settings file, give everything on the command line:

```bash
uv run ta_upload.py /data/images --api https://api.timeatlas.eu/v1 --team <team-uuid> \
  --token-file ~/.time-atlas-token --team-folder collections/maps
```

## Other ways to run the script

The script declares Python 3.10 and `httpx` in its header ([inline script metadata](https://packaging.python.org/en/latest/specifications/inline-script-metadata/)). Instead of `uv run`, you can use:

| Tool | Command |
| --- | --- |
| [pipx](https://pipx.pypa.io/) 1.4 or later | `pipx run ta_upload.py ...` |
| Python and pip | `python3 -m venv .venv && .venv/bin/pip install httpx` once, then `.venv/bin/python ta_upload.py ...` |

## How it works

You do not need this section to use the script.

- Hidden files and folders are left out, including the `._` files of macOS.
- A file counts as uploaded when the server has a file with the same name and size in the same folder. `--verify` also compares the SHA-256 checksum.
- Every upload is checked against the server's answer: name, size and SHA-256 checksum.
- When the server answers 429 (too many uploads), all uploads pause for the time the server asks.
- When the connection fails or the server answers 408, the upload is retried up to 5 times with growing pauses. After a failure while sending, the script first checks that the server does not have the file. In rare cases the server stores the file only after this check, which leaves a second copy. `--verify` reports it as `duplicate`.
- When an upload ends without an answer after the file was sent, or with another server error, the server may still be storing the file. The script waits 30 seconds and looks for it. If the file is not there yet, it is reported as `failed` and not sent again, so the server never gets it twice. The next run checks again.
- An unexpected error with one file is reported as `failed` for that file, and the other uploads go on.
- Ctrl-C lets the uploads in progress finish and then stops. A second Ctrl-C stops at once. The next run checks which files reached the server.

## Development

### Tests

The tests run the script against an in-memory API and cover lost responses, failed checks, checksum conflicts, unreadable folders and unexpected errors:

```bash
uv run --with httpx python -m unittest discover tests
```

### Test data

`tools/make_test_images.py` generates images of a given format and size. The same arguments always give the same images, so a test can be repeated without keeping the files. Uncompressed TIFF sizes are within 0.01% of the target and other formats within a few percent. The script needs the `pillow` package, which `uv run` installs.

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

### Speed tests

`--no-skip` uploads files the server already has, so the same files can be sent again. Use a new `--team-folder` for each test run. `--max-rate` limits the speed of each upload in MB/s to simulate a slow link.

A test folder can be deleted with all its files:

```bash
curl -X DELETE "https://<api>/v1/teams/<team-uuid>/files" \
  -H "Authorization: Bearer <token>" -H "Accept: application/json" \
  -H "Content-Type: application/json" -d '{"folder_prefix": "perf/run-1"}'
```
