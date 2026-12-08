{
    const form = document.querySelector('[data-oup-excel-upload]');
    if (form) {
        const input = form.elements.workbook;
        const picker = form.querySelector('label[for="workbook"]');
        const filename = form.querySelector('[data-selected-file]');
        const check = form.querySelector('button[type="submit"]');
        const chooseLabel = picker.textContent;
        const emptyLabel = filename.textContent;

        function updateSelection() {
            const file = input.files[0];
            filename.textContent = file ? file.name : emptyLabel;
            picker.textContent = file ? picker.dataset.replaceLabel : chooseLabel;
            picker.classList.toggle('admin-button-primary', !file);
            picker.classList.toggle('admin-button-secondary', Boolean(file));
            check.disabled = !file;
        }

        input.addEventListener('change', updateSelection);
        window.addEventListener('pageshow', updateSelection);
        updateSelection();
        form.classList.add('is-enhanced');
        picker.hidden = false;
        filename.hidden = false;
    }
}
