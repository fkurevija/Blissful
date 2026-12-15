/**
 * Path Mapping Management
 * Handles path mapping between the library manager and microservice
 */

let pathMappingCounter = 0;

// Add path mapping
function addPathMapping(lidarrPath = '', microPath = '') {
    const container = document.getElementById('pathMappings');
    const id = pathMappingCounter++;
    
    const mappingDiv = document.createElement('div');
    mappingDiv.className = 'path-mapping-item';
    mappingDiv.id = `mapping-${id}`;
    mappingDiv.innerHTML = `
        <input type="text" placeholder="Library Manager Path (e.g., /music)" value="${lidarrPath}" class="lidarr-path">
        <span>→</span>
        <input type="text" placeholder="Microservice Path (e.g., C:/Music)" value="${microPath}" class="micro-path">
        <button type="button" class="btn-remove" onclick="removePathMapping(${id})">✕</button>
    `;
    
    container.appendChild(mappingDiv);
}

// Remove path mapping
function removePathMapping(id) {
    const element = document.getElementById(`mapping-${id}`);
    if (element) {
        element.remove();
    }
}

// Get all path mappings
function getPathMappings() {
    const mappings = {};
    document.querySelectorAll('.path-mapping-item').forEach(mapping => {
        const lidarrPath = mapping.querySelector('.lidarr-path').value.trim();
        const microPath = mapping.querySelector('.micro-path').value.trim();
        
        if (lidarrPath && microPath) {
            mappings[microPath] = lidarrPath;
        }
    });
    return mappings;
}

// Auto-populate path mappings from the configured library manager
async function autoPopulatePathMapping() {
    showNotification('Detecting paths from the library manager...', 'info');

    try {
        const response = await fetch('/api/library-paths', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({})
        });

        const data = await response.json();

        if (data.success) {
            const container = document.getElementById('pathMappings');
            if (confirm(`Found ${data.paths.length} path(s) in the library manager. Clear existing mappings and add these?`)) {
                container.innerHTML = '';

                data.paths.forEach(path => {
                    addPathMapping(path.lidarr_path, path.suggested_local_path || path.lidarr_path);
                });

                showNotification(`Added ${data.paths.length} path mapping(s)`, 'success');
            }
        } else {
            showNotification('Error: ' + data.error, 'error');
        }
    } catch (error) {
        console.error('Error auto-detecting paths:', error);
        showNotification('Failed to detect paths from the library manager', 'error');
    }
}

window.Blissful.register({
    addPathMapping: addPathMapping,
    removePathMapping: removePathMapping,
    getPathMappings: getPathMappings,
    autoPopulatePathMapping: autoPopulatePathMapping
});
