# Data upload, chunking and embeddings

Admin → **Data upload** (`/admin`) imports catalogue and knowledge data and
builds the vector index in one step. Owners, managers and catalogue managers
can use it.

## What can be uploaded

Product rows support an optional `import_mode`:

- `upsert` (default): update the standard product fields, preserving any existing inactive publication state.
- `draft`: create an unpublished product, excluded from customer catalog and retrieval. Re-uploading the same draft is safe; an ID belonging to an existing non-draft product is rejected.
- `enrich`: update only name, category and description for an existing SKU. Prices, stock, sizes, colors and publication state are preserved. Missing SKUs are rejected.

Use `draft` for external example clothing, with unconfirmed price and stock set to `null` and sizes/colors left empty. Product uploads never reactivate archived entries. Prices must be finite and nonnegative; stock must be a nonnegative whole number or `null`.

### Multilingual clothing examples

`Data/clothing_drafts.json` contains six unpublished examples sourced from Fake Store API demonstration records. Upload this file separately through Data upload; it is intentionally not in the automatic bundled import. Preview with the existing `dry_run` option before applying. Repeat uploads use the same stable draft IDs.

Each row has `multilingual.en`, `.bn` and `.banglish`, each containing `name`, `description`, `details` and `use_case`. These fields are retained in catalog metadata and replace only importer-managed language sections on repeat upload. For active products, the sections join both lexical keywords and embedding chunks; drafts remain excluded. Descriptive `enrich` uploads may use the same structure.

`image_references` contains external HTTPS links, not downloaded or published shop images. `provenance` records source URL, retrieval date and verification status. These two fields are accepted only in draft mode. Descriptions summarize source text; images have not been visually inspected and image rights are unverified. Supplier material/performance claims are not verified specifications.

`Data/policy_faqs.json` now has 26 multilingual question sets linked to existing `POL_*` IDs. Answers come from those policies, rather than newly invented rules. FAQ import does not repeat the answer for every question. After a SQL policy edit, retrieval suppresses stale translations until refreshed translations are imported; the current SQL text and question aliases remain searchable.

The file type is detected from the content, so file names don't matter.

| File | Detected as | Notes |
| --- | --- | --- |
| JSON list with `product_id`, `name` | Products | Upsert by `product_id`. Optional: `category`, `price`, `discounted_price`, `sizes`, `colors`, `stock_count`, `status`, `description`. An empty price means "needs confirmation", never free. |
| JSON list with `id`, `topic`, `content` | Policies | Upsert by `id`; an existing policy with the same topic is reused instead of duplicated. |
| JSON object `{POL_ID: {bn, banglish}}` | Policy translations | Bangla and Banglish text are indexed with the English policy. |
| JSON list with `source_id`, `en` (`bn`, `banglish`) | Policy FAQs | Added to the policy they reference. |
| JSON list with `id`, `category`, `intent`, `queries`, `responses` | Edge-case Q&A | Each pair is one chunk, searchable in en/bn/Banglish. |
| `product_image_catalog.json` (+ optional `product_image_rag.json`) | Photo catalogue | Validated against the `product Image/` folder. The RAG export is rebuilt from the catalogue when stale. |
| CSV with `product_id,name,...` | Products | List columns use `\|`, `;` or `,` (e.g. `M\|L\|XL`). |
| CSV with `topic,content` | Policies | IDs are derived from the topic when missing. |
| `.txt` / `.md` | Knowledge document | Title = file name; published immediately; re-uploading changed text creates a new version. |

Limits: 30 files and 30 MB per upload, 6 MB per file.

## Guarantees

- **All or nothing.** Files are checked first (the table shows what each file
  was detected as). If any file is invalid, nothing is written.
- **Idempotent.** Re-uploading the same files changes nothing. Products are never
  deleted, and an uploaded product that had been archived becomes live again.
  Customers and orders are never touched.
- **Audited.** Every import is recorded in the audit trail (`data.imported`).

## Chunking and embedding

After an import, a background job builds the vector index:

- Products with photo-catalogue sections get **one vector per section**
  (appearance, purchase, care...); other products get one vector. A product
  scores by its best-matching chunk.
- Policies and knowledge documents are split on paragraph/sentence boundaries
  (about 650 characters with overlap). Every chunk is capped at 1,800 characters.
- Vectors are stored in `rag_embedding_vectors`, keyed by model identity and the
  text's hash. Only **new or changed** chunks are sent to the embedding Space;
  restarts and redeploys reuse stored vectors.
- The progress bar shows chunks embedded so far. If the Space is asleep or
  unreachable, the data is still imported and keyword search works; press
  **Embed new & changed** later. Already-embedded chunks are kept.
- **Re-embed everything** ignores stored vectors (use it after changing the
  model behind the Space). Changing `EMBEDDING_TEXT_MODEL`,
  `EMBEDDING_TEXT_REVISION` or `EMBEDDING_TEXT_DIM` does this automatically.

**Import & embed all** imports the bundled `Data/` folder: 100 products, the
17-item photo catalogue, 50 translated policies with FAQs and 24 edge cases.

## Fresh database

Set these on the server:

```dotenv
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DB
DATABASE_SCHEMA=omnicart          # isolates OmniCart tables in a shared database
DATA_AUTO_IMPORT=true             # empty catalogue → import Data/ once
ADMIN_BOOTSTRAP_EMAIL=you@example.com
ADMIN_BOOTSTRAP_PASSWORD=...      # 12–72 bytes; used only if the shop has no admin
```

On first start the app creates the schema and tables, the shop row and the
first admin. It then imports `Data/` and embeds everything in the background.
Later starts change nothing. Remove `ADMIN_BOOTSTRAP_PASSWORD` after the first
login.

`DATABASE_SCHEMA` needs a direct or session-mode connection (port 5432). Leave it
empty with a transaction-mode pooler, such as a Neon `-pooler` host.
