PYTHON ?= python3
INPUT  ?= input
OUTPUT ?= output
URL    ?=
PAGES  ?= auto
DELAY  ?= 1-10
FORCE  ?=

.PHONY: convert fetch clean help

help:
	@echo "Доступные команды:"
	@echo "  make convert  — сконвертировать все HTML из $(INPUT)/ в Markdown в $(OUTPUT)/"
	@echo "  make fetch    — скачать страницы темы 4PDA в $(INPUT)/ (только showtopic)"
	@echo "  make clean    — удалить папку $(OUTPUT)/"
	@echo ""
	@echo "Скачивание темы:"
	@echo "  make fetch URL='https://4pda.to/forum/index.php?showtopic=1082943'"
	@echo "Переменные make fetch:"
	@echo "  URL   — ссылка на тему 4PDA с showtopic=<номер> (обязательна)"
	@echo "  PAGES — что качать (по умолчанию auto):"
	@echo "          auto     — докачать отсутствующие страницы (все, если папки темы ещё нет)"
	@echo "          last..1  — все страницы от последней к первой"
	@echo "          last..K  — от последней до K включительно"
	@echo "          A..B     — диапазон страниц включительно по убыванию (например, 143..122)"
	@echo "          last:N   — последние N страниц"
	@echo "          last     — только последняя страница; N — только страница N"
	@echo "  DELAY — пауза между запросами: A-B или число секунд (по умолчанию 1-10; 0 — без паузы)"
	@echo "  FORCE — FORCE=1 перекачать выбранные существующие страницы (в auto не действует)"
	@echo "  INPUT — папка для HTML (по умолчанию input)"
	@echo ""
	@echo "Можно переопределить папки: make convert INPUT=путь OUTPUT=путь"

convert:
	@$(PYTHON) convert.py --input "$(INPUT)" --output "$(OUTPUT)"

fetch:
	@if [ -z "$(URL)" ]; then \
		echo "Ошибка: не задан URL темы."; \
		echo "Пример: make fetch URL='https://4pda.to/forum/index.php?showtopic=1082943' PAGES='last:5'"; \
		exit 1; \
	fi
	@$(PYTHON) fetch.py --url "$(URL)" --pages "$(PAGES)" --input "$(INPUT)" --delay "$(DELAY)" $(if $(filter-out 0,$(FORCE)),--force,)

clean:
	@rm -rf "$(OUTPUT)"
	@echo "Удалено: $(OUTPUT)/"
