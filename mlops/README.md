# MLOps

# Model evaluation and artifact storage

Detailed AI traces are captured only when a versioned benchmark case is run through the Spring Boot evaluation API. The existing `evaluation_runs` and `evaluation_results` remain the run catalog; V21 adds `dataset_version` and a bounded `technical_trace` JSONB snapshot. Human judgments remain in their existing tables and are not inferred from technical validity. Live-query evaluation does not persist raw model output.

Technical summaries report schema/evidence-span validation, deterministic-gate behavior, failures, language-model loading/inference latency, query-embedding latency, and model/runtime identity. They are not measures of intent accuracy or recommendation relevance. Human quality still requires genuine reviewer judgments through `/evaluation`.

`artifact_store.py` publishes immutable, SHA-256 inventoried directories and verifies/restores them without overwrite. The manual Colab workflow is in `notebooks/cinesense_model_storage.ipynb`; it uses normal interactive Drive mount authorization and stores the two configured Qwen model revisions under `MyDrive/CineSense/models/`. Google Drive authorization and persistent transfer have not yet been independently verified.

After downloading a verified artifact folder from Drive to Windows, run `scripts/verify_model_backup.ps1` to validate manifest identity and checksums, check free space, and publish a new immutable copy outside the repository at `C:\CineSense-Backups\models\`. The script refuses to replace an existing version. A successful notebook run and successful Windows script run are separate required pieces of evidence.

No model weights, caches, or catalog data belong in this repository. Do not upload `.env` or credentials in the Colab helper upload step.
