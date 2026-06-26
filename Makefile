.PHONY: install test run docker-up docker-down lint demo

install:
	pip install -r requirements.txt

test:
	python -m pytest tests/ -v --tb=short

run:
	uvicorn app.main:app --reload --port 8000

docker-up:
	docker compose up --build -d

docker-down:
	docker compose down

demo:
	@echo "=== Initializing fleet ==="
	curl -s -X POST "http://localhost:8000/api/v1/fleet/initialize?count=96" | python -m json.tool
	@echo "\n=== Creating canary campaign ==="
	curl -s -X POST "http://localhost:8000/api/v1/campaigns" \
		-H "Content-Type: application/json" \
		-d '{"target_version":"2.5.0","source_version":"2.4.1","strategy":"canary"}' | python -m json.tool
	@echo "\n=== Fleet metrics ==="
	curl -s "http://localhost:8000/api/v1/metrics" | python -m json.tool
	@echo "\nAPI docs available at: http://localhost:8000/docs"
