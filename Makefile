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
