.PHONY: test synth documents diagrams

test:
	python3 -m pytest

synth:
	npx cdk synth --quiet

documents:
	python3 scripts/make_documents.py

diagrams:
	python3 docs/diagrams/build_diagrams.py

diagrams-png:
	AWS_ICONS_DIR=package/icons python3 docs/diagrams/render_png.py

live-titan:
	python3 scripts/live_titan.py

live-cin7:
	python3 scripts/live_cin7.py --days 7

live-frankfurter:
	python3 scripts/live_frankfurter.py --from 2026-10-17 --to 2026-10-24

replay-shopify:
	python3 scripts/replay_shopify.py

live-mercury:
	python3 scripts/live_mercury.py

evals:
	python3 scripts/run_evals.py
