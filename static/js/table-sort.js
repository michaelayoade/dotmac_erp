/**
 * Table column sorting — works with compact_filters and live_search forms.
 *
 * Header buttons update the GET filter form's sort inputs and submit it.
 */
(function () {
  // On page load, pre-populate hidden sort inputs from URL query params
  // so that filter/search changes preserve the active sort state.
  function seedSortInputs() {
    var params = new URLSearchParams(window.location.search);
    var sort = params.get("sort");
    var sortDir = params.get("sort_dir");
    document.querySelectorAll('[data-live-search] form[method="get"]').forEach(function (form) {
      var limit = params.get("limit");
      if (limit && !form.querySelector('input[name="limit"]')) {
        var limitInput = document.createElement("input");
        limitInput.type = "hidden";
        limitInput.name = "limit";
        limitInput.value = limit;
        form.appendChild(limitInput);
      }
      if (!sort) return;

      var sortInput = form.querySelector('input[name="sort"]');
      var dirInput  = form.querySelector('input[name="sort_dir"]');

      if (!sortInput) {
        sortInput = document.createElement("input");
        sortInput.type = "hidden";
        sortInput.name = "sort";
        form.appendChild(sortInput);
      }
      if (!dirInput) {
        dirInput = document.createElement("input");
        dirInput.type = "hidden";
        dirInput.name = "sort_dir";
        form.appendChild(dirInput);
      }

      sortInput.value = sort;
      dirInput.value  = sortDir || "desc";
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", seedSortInputs);
  } else {
    seedSortInputs();
  }

  document.addEventListener("click", function (e) {
    var button = e.target.closest("button[data-sort-column]");
    if (!button) return;

    var column = button.getAttribute("data-sort-column");
    var page = button.closest(".page-enter") || button.closest("main") || document;
    var form = page.querySelector('[data-live-search] form[method="get"]');
    if (!form) return;

    // Read current sort state from the form
    var sortInput = form.querySelector('input[name="sort"]');
    var dirInput  = form.querySelector('input[name="sort_dir"]');

    if (!sortInput) {
      sortInput = document.createElement("input");
      sortInput.type = "hidden";
      sortInput.name = "sort";
      form.appendChild(sortInput);
    }
    if (!dirInput) {
      dirInput = document.createElement("input");
      dirInput.type = "hidden";
      dirInput.name = "sort_dir";
      form.appendChild(dirInput);
    }

    // Toggle direction if same column, else default to asc
    var newDir = "asc";
    if (sortInput.value === column) {
      newDir = dirInput.value === "asc" ? "desc" : "asc";
    }

    sortInput.value = column;
    dirInput.value  = newDir;

    // Submit through the form so HTMX or the normal GET fallback can handle it.
    form.requestSubmit();
  });
})();
