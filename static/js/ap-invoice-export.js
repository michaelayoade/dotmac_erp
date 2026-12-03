/* AP invoice export chooser. Both options only download files. */
document.addEventListener('DOMContentLoaded', () => {
    const dialog = document.getElementById('ap-invoice-export-dialog');
    const trigger = document.getElementById('ap-invoice-export-open');
    if (!dialog || !trigger) return;

    const form = document.getElementById('ap-invoice-data-export-form');
    const fullButton = document.getElementById('ap-invoice-full-export');
    const submitButton = document.getElementById('ap-invoice-data-export-submit');
    const errorBox = document.getElementById('ap-invoice-export-errors');
    let selectedIds = null;
    let fullExport = null;

    function clearErrors() {
        errorBox.replaceChildren();
        errorBox.hidden = true;
    }

    function showErrors(message, errors = []) {
        errorBox.replaceChildren();
        const heading = document.createElement('strong');
        heading.textContent = message;
        errorBox.appendChild(heading);
        if (errors.length) {
            const list = document.createElement('ul');
            errors.forEach(error => {
                const item = document.createElement('li');
                item.textContent = error;
                list.appendChild(item);
            });
            errorBox.appendChild(list);
        }
        errorBox.hidden = false;
        errorBox.focus();
    }

    function open(ids, exportFull) {
        selectedIds = ids;
        fullExport = exportFull;
        clearErrors();
        dialog.showModal();
    }

    trigger.addEventListener('click', () => {
        open(null, () => window.exportAll('/finance/ap/invoices/export'));
    });
    window.addEventListener('ap-invoice-export:open', event => {
        open(event.detail.ids, event.detail.fullExport);
    });
    fullButton.addEventListener('click', () => {
        const runExport = fullExport;
        dialog.close();
        if (runExport) runExport();
    });
    dialog.addEventListener('close', () => {
        selectedIds = null;
        fullExport = null;
        dialog.returnValue = '';
        clearErrors();
    });

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!form.reportValidity()) return;

        const payload = {};
        if (selectedIds !== null) {
            payload.ids = selectedIds;
        } else {
            const params = new URLSearchParams(window.location.search);
            for (const key of ['search', 'status', 'supplier_id', 'start_date', 'end_date']) {
                payload[key] = params.get(key) || '';
            }
        }

        clearErrors();
        submitButton.disabled = true;
        try {
            const response = await fetch(form.action, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '',
                },
                body: JSON.stringify(payload),
            });
            if (!response.ok) {
                const body = await response.json().catch(() => ({}));
                const detail = body.detail || 'Data upload export failed';
                if (typeof detail === 'object' && !Array.isArray(detail)) {
                    showErrors(detail.message || 'Data upload export failed', detail.errors || []);
                } else if (Array.isArray(detail)) {
                    showErrors('Check the export request', detail.map(error => error.msg || String(error)));
                } else {
                    showErrors(String(detail));
                }
                return;
            }
            if (response.status === 202) {
                const queued = await response.json();
                dialog.close();
                window.exportToast(queued.message, 'info');
                window.pollBackgroundExport(queued.status_url, 'Data upload', 0);
                return;
            }
            const exportedCount = Number(response.headers.get('X-Exported-Invoices') || 0);
            const missingCount = Number(response.headers.get('X-Missing-Invoices') || 0);
            await window.saveResponseAsDownload(response);
            dialog.close();
            if (missingCount) {
                window.exportToast(
                    `${exportedCount} invoices exported; ${missingCount} selected invoices were unavailable.`,
                    'warning'
                );
            } else if (!exportedCount) {
                window.exportToast('No invoices matched. A header-only spreadsheet was downloaded.', 'warning');
            } else {
                window.exportToast('Data upload export downloaded', 'success');
            }
        } catch (error) {
            showErrors('Network error. Please try again.');
        } finally {
            submitButton.disabled = false;
        }
    });
});
