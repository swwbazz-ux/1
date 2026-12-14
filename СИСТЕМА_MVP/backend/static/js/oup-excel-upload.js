{
    const form = document.querySelector('[data-oup-excel-upload]');
    if (form) {
        const input = form.elements.workbook;
        const picker = form.querySelector('label[for="workbook"]');
        const filename = form.querySelector('[data-selected-file]');
        const check = form.querySelector('button[type="submit"]');
        const label = picker.querySelector('span') || picker;
        const chooseLabel = label.textContent;
        const checkLabel = check.textContent;
        const emptyLabel = filename.textContent;

        function updateSelection() {
            const file = input.files[0];
            filename.textContent = file ? file.name : emptyLabel;
            label.textContent = file ? picker.dataset.replaceLabel : chooseLabel;
            picker.classList.toggle('admin-button-primary', !file);
            picker.classList.toggle('admin-button-secondary', Boolean(file));
            check.disabled = !file;
            check.textContent = checkLabel;
            form.removeAttribute('aria-busy');
        }

        input.addEventListener('change', updateSelection);
        form.addEventListener('submit', function (event) {
            if (event.defaultPrevented) return;
            if (form.getAttribute('aria-busy') === 'true') {
                event.preventDefault();
                return;
            }
            form.setAttribute('aria-busy', 'true');
            check.textContent = 'Проверяем файл…';
            check.disabled = true;
        });
        window.addEventListener('pageshow', updateSelection);
        updateSelection();
        form.classList.add('is-enhanced');
        picker.hidden = false;
        filename.hidden = false;
    }
}
