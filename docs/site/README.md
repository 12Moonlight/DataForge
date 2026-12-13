# DataForge documentation site

From the repository root, preview with Python 3.11 or later.

```sh
python -m http.server 8000 --bind 127.0.0.1 --directory docs/site
```

Open [the local preview](http://127.0.0.1:8000/) and stop the server with Ctrl+C.
You can also open `index.html` directly. No build, JavaScript, remote fonts or CDN requests are required. GitHub and PyPI links need a connection when followed.

The [Pages workflow](../../.github/workflows/docs-pages.yml) uploads this directory unchanged. Set the repository's Pages source to GitHub Actions. Pushes to `main` that change this directory or the workflow trigger publication. Manual dispatch is also available.
