/* Paged metadata + a bounded DOM. Image requests start only inside the viewport. */
class PhotoManager {
    constructor() {
        this.viewport = document.getElementById("photoViewport");
        this.spacer = document.getElementById("photoSpacer");
        this.status = document.getElementById("libraryStatus");
        this.count = document.getElementById("photoCount");
        this.refreshButton = document.getElementById("refreshPhotos");
        this.pageSize = 100;
        this.maxPages = 6;
        this.rowHeight = 236;
        // Avoid browser scroll-height limits even for millions of photo rows.
        this.maxHeight = 8000000;
        this.pages = new Map();
        this.pending = new Map();
        this.cards = new Map();
        this.total = 0;
        this.version = null;
        this.epoch = 0;
        this.columns = 1;
        this.logicalTop = 0;
        this.ready = false;
        this.deleting = false;
        this.frame = null;
        this.images = new IntersectionObserver(entries => {
            for (const entry of entries) {
                if (entry.isIntersecting && entry.target.isConnected) {
                    entry.target.src = entry.target.dataset.src;
                    this.images.unobserve(entry.target);
                }
            }
        }, { root: this.viewport, rootMargin: "0px" });
        this.viewport.addEventListener("scroll", () => {
            const physicalRange = Math.max(0, this.physicalHeight - this.viewport.clientHeight);
            const logicalRange = Math.max(0, this.logicalHeight - this.viewport.clientHeight);
            this.logicalTop = physicalRange ? this.viewport.scrollTop / physicalRange * logicalRange : 0;
            this.scheduleRender();
        });
        this.viewport.addEventListener("wheel", event => {
            if (event.ctrlKey || this.logicalHeight <= this.maxHeight) return;
            const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? this.viewport.clientHeight : 1;
            const next = this.clampScroll(this.logicalTop + event.deltaY * unit);
            if (next !== this.logicalTop) {
                event.preventDefault();
                this.scrollTo(next);
            }
        }, { passive: false });
        this.viewport.addEventListener("keydown", event => {
            if (event.target !== this.viewport) return;
            const positions = {
                ArrowDown: this.logicalTop + 40, ArrowUp: this.logicalTop - 40,
                PageDown: this.logicalTop + this.viewport.clientHeight,
                PageUp: this.logicalTop - this.viewport.clientHeight,
                Home: 0, End: this.logicalHeight,
            };
            if (Object.hasOwn(positions, event.key)) {
                event.preventDefault();
                this.scrollTo(positions[event.key]);
            }
        });
        this.refreshButton.addEventListener("click", () => this.refresh());
        this.resize = new ResizeObserver(() => this.layout());
        this.resize.observe(this.viewport);
        this.layout();
        this.refresh();
    }

    clampScroll(value) {
        return Math.max(0, Math.min(value, Math.max(0, this.logicalHeight - this.viewport.clientHeight)));
    }

    scrollTo(value) {
        this.logicalTop = this.clampScroll(value);
        const logicalRange = Math.max(0, this.logicalHeight - this.viewport.clientHeight);
        const physicalRange = Math.max(0, this.physicalHeight - this.viewport.clientHeight);
        this.viewport.scrollTop = logicalRange ? this.logicalTop / logicalRange * physicalRange : 0;
        this.scheduleRender();
    }

    layout() {
        const firstItem = Math.floor(this.logicalTop / this.rowHeight) * this.columns;
        const width = this.viewport.clientWidth;
        this.columns = Math.max(1, Math.floor((width + 16) / 196));
        this.cardWidth = (width - 16 * (this.columns - 1)) / this.columns;
        this.logicalHeight = Math.ceil(this.total / this.columns) * this.rowHeight;
        this.physicalHeight = Math.min(this.logicalHeight, this.maxHeight);
        this.spacer.style.height = `${this.physicalHeight}px`;
        this.scrollTo(Math.floor(firstItem / this.columns) * this.rowHeight);
    }

    scheduleRender() {
        if (this.frame !== null) return;
        this.frame = requestAnimationFrame(() => {
            this.frame = null;
            this.render();
        });
    }

    clearCards() {
        for (const card of this.cards.values()) this.removeCard(card);
        this.cards.clear();
    }

    removeCard(card) {
        const image = card.querySelector("img");
        if (image) {
            this.images.unobserve(image);
            image.removeAttribute("src");
        }
        card.remove();
    }

    async refresh() {
        const epoch = ++this.epoch;
        const anchor = this.logicalTop;
        this.ready = false;
        this.refreshButton.disabled = true;
        this.viewport.setAttribute("aria-busy", "true");
        this.status.textContent = "Loading photos…";
        if (this.refreshController) this.refreshController.abort();
        for (const request of this.pending.values()) request.abort();
        this.pending.clear();
        this.pages.clear();
        this.clearCards();
        const controller = new AbortController();
        this.refreshController = controller;
        try {
            const response = await fetch(`/api/photos?offset=0&limit=${this.pageSize}`, { signal: controller.signal });
            if (!response.ok) throw new Error(await response.text());
            const page = await response.json();
            if (epoch !== this.epoch) return;
            this.total = page.total;
            this.version = page.version;
            this.pages.set(0, page.items);
            this.ready = true;
            this.count.textContent = `(${this.total.toLocaleString()})`;
            this.status.textContent = this.total ? "" : "No photos uploaded yet.";
            this.logicalTop = anchor;
            this.layout();
        } catch (error) {
            if (epoch === this.epoch && error.name !== "AbortError") {
                this.status.textContent = `Could not load photos: ${error.message}. Use Refresh to retry.`;
            }
        } finally {
            if (epoch === this.epoch) {
                this.refreshButton.disabled = false;
                this.viewport.setAttribute("aria-busy", "false");
            }
        }
    }

    async fetchPage(offset) {
        if (this.pages.has(offset) || this.pending.has(offset)) return;
        const controller = new AbortController();
        const epoch = this.epoch;
        this.pending.set(offset, controller);
        try {
            const query = new URLSearchParams({ offset, limit: this.pageSize, version: this.version });
            const response = await fetch(`/api/photos?${query}`, { signal: controller.signal });
            if (epoch !== this.epoch) return;
            if (response.status === 409) {
                this.refresh();
                return;
            }
            if (!response.ok) throw new Error(await response.text());
            const page = await response.json();
            if (epoch !== this.epoch) return;
            this.pages.set(offset, page.items);
            this.scheduleRender();
        } catch (error) {
            if (epoch === this.epoch && error.name !== "AbortError") {
                this.status.textContent = `Could not load photos: ${error.message}. Use Refresh to retry.`;
            }
        } finally {
            if (this.pending.get(offset) === controller) this.pending.delete(offset);
        }
    }

    render() {
        if (!this.ready) return;
        const firstRow = Math.max(0, Math.floor(this.logicalTop / this.rowHeight) - 1);
        const lastRow = Math.ceil((this.logicalTop + this.viewport.clientHeight) / this.rowHeight) + 1;
        const start = firstRow * this.columns;
        const end = Math.min(this.total, lastRow * this.columns);
        const neededPages = new Set();
        for (let index = start; index < end; index++) {
            neededPages.add(Math.floor(index / this.pageSize) * this.pageSize);
        }
        // Cancel page requests skipped by fast scrolling; never accumulate work.
        for (const [offset, controller] of this.pending) {
            if (!neededPages.has(offset)) {
                controller.abort();
                this.pending.delete(offset);
            }
        }
        for (const offset of neededPages) this.fetchPage(offset);
        for (const [index, card] of this.cards) {
            if (index < start || index >= end) {
                this.removeCard(card);
                this.cards.delete(index);
            }
        }
        for (let index = start; index < end; index++) {
            const offset = Math.floor(index / this.pageSize) * this.pageSize;
            const item = this.pages.get(offset)?.[index - offset];
            let card = this.cards.get(index);
            if (!card || (item && card.dataset.filename !== item.filename)) {
                if (card) this.removeCard(card);
                card = this.makeCard(item, index);
                this.cards.set(index, card);
                this.spacer.append(card);
            }
            const row = Math.floor(index / this.columns);
            const top = row * this.rowHeight - this.logicalTop + this.viewport.scrollTop;
            card.style.top = `${top}px`;
            card.style.left = `${(index % this.columns) * (this.cardWidth + 16)}px`;
            card.style.width = `${this.cardWidth}px`;
        }
        for (const offset of this.pages.keys()) {
            if (this.pages.size <= this.maxPages) break;
            if (!neededPages.has(offset)) this.pages.delete(offset);
        }
    }

    makeCard(item, index) {
        const card = document.createElement("div");
        card.className = "photo-card";
        card.setAttribute("role", "listitem");
        card.setAttribute("aria-posinset", index + 1);
        card.setAttribute("aria-setsize", this.total);
        if (!item) {
            card.textContent = "Loading…";
            return card;
        }
        card.dataset.filename = item.filename;
        const frame = document.createElement("div");
        frame.className = "thumbnail";
        const image = document.createElement("img");
        image.alt = `Thumbnail: ${item.filename}`;
        image.dataset.src = item.thumbnail_url;
        image.decoding = "async";
        image.addEventListener("error", () => { frame.textContent = "Thumbnail unavailable"; });
        frame.append(image);
        const name = document.createElement("div");
        name.className = "photo-name";
        name.textContent = item.filename;
        name.title = item.filename;
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "Delete";
        button.setAttribute("aria-label", `Delete ${item.filename}`);
        button.addEventListener("click", () => this.deletePhoto(item.filename));
        card.append(frame, name, button);
        this.images.observe(image);
        return card;
    }

    async deletePhoto(filename) {
        if (this.deleting || !window.confirm(`Delete "${filename}"? This permanently removes the original file.`)) return;
        this.deleting = true;
        for (const card of this.cards.values()) {
            const button = card.querySelector("button");
            if (button) button.disabled = true;
        }
        this.status.textContent = "Deleting photo…";
        try {
            const response = await fetch(`/api/photos?${new URLSearchParams({ filename })}`, { method: "DELETE" });
            // Another operator may already have deleted it. Refresh either way.
            if (!response.ok && response.status !== 404) throw new Error(await response.text());
            await this.refresh();
        } catch (error) {
            this.status.textContent = `Delete failed: ${error.message}`;
        } finally {
            this.deleting = false;
            for (const card of this.cards.values()) {
                const button = card.querySelector("button");
                if (button) button.disabled = false;
            }
        }
    }
}

window.photoManager = new PhotoManager();
