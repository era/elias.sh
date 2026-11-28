SQUID ?= squid
POSTS_DIR ?= markdown/posts
NAME ?=

.PHONY: all build new new-post help

all: build

build:
	./build.sh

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
	@echo '  make new NAME=<slug>  Create $(POSTS_DIR)/<slug>.md'
	@echo '  make help             Show this help'
