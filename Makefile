SQUID ?= squid
POSTS_DIR ?= markdown/posts
NAME ?=

.PHONY: all build new new-post publish help

all: build

build:
	./build.sh

publish: build
	python3 tools/standard_site.py publish

new new-post:
	@if [ -z "$(NAME)" ]; then \
		echo 'usage: make new NAME=my-post-slug'; \
		exit 2; \
	fi
	$(SQUID) new $(POSTS_DIR) "$(NAME)"
	@echo "Created $(POSTS_DIR)/$(NAME).md"

help:
	@echo 'Targets:'
	@echo '  make build            Build the site into output/'
	@echo '  make publish          Publish standard.site records (ATPROTO_APP_PASSWORD required)'
	@echo '  make new NAME=<slug>  Create $(POSTS_DIR)/<slug>.md'
	@echo '  make help             Show this help'
