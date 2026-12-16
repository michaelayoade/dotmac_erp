function calendarParticipantList(initialPage, endpoint) {
    return {
        items: initialPage.items,
        page: initialPage.page,
        total: initialPage.total,
        totalPages: initialPage.total_pages,
        query: '',
        loading: false,
        error: '',
        requestedPage: initialPage.page,
        requestId: 0,

        async loadPage(targetPage) {
            if (targetPage < 1 || (targetPage > this.totalPages && !this.query)) return;
            const requestId = ++this.requestId;
            this.requestedPage = targetPage;
            this.loading = true;
            this.error = '';
            const query = this.query;
            const params = new URLSearchParams({ page: String(targetPage), q: query });
            try {
                const response = await fetch(`${endpoint}?${params}`, {
                    headers: { Accept: 'application/json' },
                });
                if (!response.ok) throw new Error('Request failed');
                const result = await response.json();
                if (!Array.isArray(result.items) || !Number.isInteger(result.page)
                    || !Number.isInteger(result.total) || !Number.isInteger(result.total_pages)) {
                    throw new Error('Invalid response');
                }
                if (requestId !== this.requestId || query !== this.query) return;
                this.items = result.items;
                this.page = result.page;
                this.total = result.total;
                this.totalPages = result.total_pages;
            } catch (_error) {
                if (requestId === this.requestId && query === this.query) {
                    this.error = 'Unable to load participants. Please try again.';
                }
            } finally {
                if (requestId === this.requestId) this.loading = false;
            }
        },
    };
}
