import os
import zipfile
import shutil
import uuid
import re
import json
import time
from pathlib import Path
from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from werkzeug.utils import secure_filename
from PyPDF2 import PdfMerger

app = Flask(__name__)
CORS(app)  # Permitir CORS para el frontend

@app.route('/')
def ping():
    return jsonify({"status": "ok", "message": "Backend is awake"}), 200

# Configuración

TEMP_FOLDER = 'temp'
ALLOWED_EXTENSIONS = {'zip', 'pdf'}

# Crear carpetas si no existen
# Crear carpetas si no existen y limpiar temp al inicio
def cleanup_temp_folder():
    """Limpiar la carpeta temporal al iniciar para evitar acumulación"""
    if os.path.exists(TEMP_FOLDER):
        try:
            shutil.rmtree(TEMP_FOLDER)
        except Exception as e:
            print(f"Advertencia: No se pudo limpiar completamente la carpeta temp: {e}")
    os.makedirs(TEMP_FOLDER, exist_ok=True)

MAX_SESSION_AGE = 3600  # 1 hora en segundos

def cleanup_old_sessions():
    """Eliminar sesiones temporales antiguas y liberar memoria"""
    if not os.path.exists(TEMP_FOLDER):
        return
        
    current_time = time.time()
    
    # Limpiar carpetas físicas
    for item in os.listdir(TEMP_FOLDER):
        item_path = os.path.join(TEMP_FOLDER, item)
        
        # Si es un directorio y corresponde a una sesión
        if os.path.isdir(item_path):
            try:
                # Verificar tiempo de última modificación
                if current_time - os.path.getmtime(item_path) > MAX_SESSION_AGE:
                    shutil.rmtree(item_path)
                    
                    # Limpiar memoria si existe
                    if item in groups_storage:
                        del groups_storage[item]
                    if item in files_storage:
                        del files_storage[item]
            except Exception as e:
                print(f"Error limpiando sesión antigua {item}: {e}")
    
    # Limpiar referencias en memoria que ya no tienen carpeta física (por si acaso)
    # Esto maneja el caso donde la carpeta se borró manualmente o por reinicio
    existing_sessions = set(os.listdir(TEMP_FOLDER))
    
    # Crear listas de claves a eliminar para evitar error por modificación durante iteración
    sessions_to_remove = [sid for sid in groups_storage if sid not in existing_sessions]
    for sid in sessions_to_remove:
        del groups_storage[sid]
        
    files_to_remove = [sid for sid in files_storage if sid not in existing_sessions]
    for sid in files_to_remove:
        del files_storage[sid]

cleanup_temp_folder()

# Almacenamiento en memoria de grupos (en producción usar base de datos)
groups_storage = {}
files_storage = {}  # Almacena los archivos PDFs extraídos
current_group_id = 0  # Contador global para IDs de grupos


def allowed_file(filename):
    """Verificar si el archivo tiene una extensión permitida"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS



def extract_group_key(filename):
    """Extraer la clave del grupo basada en primeras siglas (1-5 letras) y primeros números (1-7 dígitos)"""
    name = Path(filename).stem
    name = re.sub(r'[-_]\d+$', '', name)
    
    # Extraer primeras siglas: hasta 5 letras mayúsculas consecutivas
    siglas_match = re.match(r'^([A-Z]{1,5})', name)
    siglas = siglas_match.group(1) if siglas_match else ''
    
    # Extraer primeros números: hasta 7 dígitos consecutivos
    num_match = re.search(r'(\d{1,7})', name)
    num = num_match.group(1) if num_match else ''
    
    return f"{siglas}{num}"


def get_group_key(filename):
    """Obtener la clave única del grupo"""
    identifier = extract_group_key(filename)
    return identifier.strip()


def format_group_name(key):
    """Formatear la clave del grupo para mostrar como nombre (ej: 'ALA14' -> 'ALA 14')"""
    match = re.match(r'^([A-Z]+)(\d+)', key)
    if match:
        return f"{match.group(1)} {match.group(2)}"
    return key



def group_similar_files(files):
    """Agrupar archivos estrictamente por primeras 1-5 siglas y primeros 1-7 números idénticos. Cada PDF pertenece a exactamente un grupo."""
    if not files:
        return []
    
    # Crear un diccionario de grupos por clave
    groups_dict = {}
    
    for file_info in files:
        group_key = get_group_key(file_info['name'])
        base_name = format_group_name(group_key)
        
        if group_key not in groups_dict:
            groups_dict[group_key] = {
                'baseName': base_name,
                'pdfs': [],
                'group_key': group_key
            }
        
        groups_dict[group_key]['pdfs'].append(file_info)
    
    # Convertir a lista de grupos con IDs
    groups = []
    for idx, (key, group) in enumerate(groups_dict.items(), 1):
        group['id'] = idx
        group['created_by'] = 'auto'
        group.pop('group_key', None)
        groups.append(group)
    
    return groups



def find_group(group_id):
    """Buscar un grupo por su ID global en todas las sesiones"""
    for sess_id, groups in groups_storage.items():
        for idx, group in enumerate(groups):
            if group.get('global_id') == group_id:
                return group, sess_id, idx
    return None, None, None


def find_pdf(pdf_id):
    """Buscar un PDF por su ID en todas las sesiones"""
    for sess_id, files_data in files_storage.items():
        found_pdf = next(
            (f for f in files_data['pdf_files'] if f['id'] == pdf_id),
            None
        )
        if found_pdf:
            return found_pdf, sess_id
    return None, None


@app.route('/api/analyze', methods=['POST'])
def analyze_zip():
    """Analizar archivos ZIP o PDFs individuales (múltiples permitidos) y agrupar PDFs por nombres similares"""
    try:
        files = request.files.getlist('file')
        
        if not files:
            return jsonify({'error': 'No se proporcionaron archivos'}), 400
        
        # Verificar si hay una sesión existente para reutilizar
        cleanup_old_sessions()
        existing_session_id = request.form.get('session_id')
        
        if existing_session_id and existing_session_id in groups_storage:
            # Reutilizar sesión existente
            session_id = existing_session_id
            temp_dir = files_storage[session_id]['temp_dir']
        else:
            # Crear nueva sesión
            session_id = str(uuid.uuid4())
            temp_dir = os.path.join(TEMP_FOLDER, session_id)
            os.makedirs(temp_dir, exist_ok=True)
            groups_storage[session_id] = []
            files_storage[session_id] = {
                'temp_dir': temp_dir,
                'pdf_files': []
            }
        
        pdf_files = []
        
        # Procesar cada archivo
        for file in files:
            if file.filename == '':
                continue
            
            if not allowed_file(file.filename):
                continue
            
            # Procesar el archivo (PDF individual o ZIP)
            if file.filename.lower().endswith('.pdf'):
                # Es un PDF individual
                existing_count = len(files_storage[session_id]['pdf_files']) + len(pdf_files)
                stored_path = os.path.join(temp_dir, f'pdf_{existing_count + 1}_{secure_filename(file.filename)}')
                file.save(stored_path)
                
                pdf_files.append({
                    'id': existing_count + 1,
                    'name': file.filename,
                    'path': stored_path
                })
            else:
                # Es un ZIP
                zip_path = os.path.join(temp_dir, secure_filename(file.filename))
                file.save(zip_path)
                
                # Extraer ZIP
                extract_dir = os.path.join(temp_dir, 'extracted')
                os.makedirs(extract_dir, exist_ok=True)
                
                try:
                    with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                        zip_ref.extractall(extract_dir)
                        
                        # Buscar todos los PDFs
                        existing_count = len(files_storage[session_id]['pdf_files']) + len(pdf_files)
                        for root, _, files_list in os.walk(extract_dir):
                            for filename in files_list:
                                if filename.lower().endswith('.pdf'):
                                    pdf_path = os.path.join(root, filename)
                                    # Copiar PDF a almacenamiento temporal
                                    pdf_id = existing_count + len(pdf_files) + 1
                                    stored_path = os.path.join(temp_dir, f'pdf_{pdf_id}_{secure_filename(filename)}')
                                    shutil.copy2(pdf_path, stored_path)
                                    
                                    pdf_files.append({
                                        'id': pdf_id,
                                        'name': filename,
                                        'path': stored_path
                                    })
                except zipfile.BadZipFile:
                    return jsonify({'error': f'El archivo ZIP {file.filename} está corrupto o no es válido'}), 400
        
        if not pdf_files:
            return jsonify({'error': 'No se encontraron archivos PDF válidos'}), 400
        
        # Agregar los nuevos PDFs a la lista de archivos de la sesión
        existing_files = files_storage[session_id]['pdf_files']
        max_id = max([f['id'] for f in existing_files], default=0)
        
        # Ajustar IDs de los nuevos PDFs para que sean únicas
        for pdf in pdf_files:
            max_id += 1
            pdf['id'] = max_id
            existing_files.append(pdf)
        
        # Separar grupos manuales y automáticos existentes
        existing_groups = groups_storage.get(session_id, [])
        manual_groups = [g for g in existing_groups if g.get('created_by') == 'manual']
        auto_groups = [g for g in existing_groups if g.get('created_by') == 'auto']
        
        # Obtener PDFs de grupos automáticos
        auto_pdfs = []
        for g in auto_groups:
            auto_pdfs.extend(g['pdfs'])
        
        # PDFs a reagrupar: auto existentes + nuevos
        pdfs_to_group = auto_pdfs + pdf_files
        
        # Reagrupar
        all_groups = group_similar_files(pdfs_to_group)
        
        # Asignar IDs globales únicos a los nuevos grupos
        global current_group_id
        for group in all_groups:
            current_group_id += 1
            group['global_id'] = current_group_id
            group['session_id'] = session_id
        
        # Combinar: manuales primero, luego automáticos reagrupados
        groups_storage[session_id] = manual_groups + all_groups
        
        # Preparar respuesta con todos los grupos de la sesión
        response_groups = []
        for group in groups_storage[session_id]:
            response_groups.append({
                'id': group['global_id'],
                'baseName': group['baseName'],
                'created_by': group.get('created_by', 'auto'),
                'pdfs': [{'id': pdf['id'], 'name': pdf['name']} for pdf in group['pdfs']]
            })
        
        return jsonify({
            'session_id': session_id,
            'groups': response_groups
        }), 200
        
    except Exception as e:
        return jsonify({'error': f'Error al procesar el archivo: {str(e)}'}), 500


@app.route('/api/groups/<int:group_id>', methods=['PUT'])
def update_group(group_id):
    """Actualizar un grupo (agregar, eliminar, reordenar PDFs o cambiar nombre)"""
    try:
        group, session_id, _ = find_group(group_id)
        
        if not group:
            return jsonify({'error': 'Grupo no encontrado'}), 404
        
        # Verificar si hay archivos en la solicitud (multipart/form-data)
        if request.content_type and 'multipart/form-data' in request.content_type:
            # Manejar PDFs nuevos subidos
            files_data = files_storage[session_id]['pdf_files']
            updated_pdfs = list(group['pdfs'])  # Copiar PDFs existentes
            
            # Procesar archivos subidos
            for key, file in request.files.items():
                if file and file.filename.endswith('.pdf'):
                    # Guardar nuevo PDF
                    pdf_id = max([f['id'] for f in files_data], default=0) + 1
                    stored_path = os.path.join(files_storage[session_id]['temp_dir'], 
                                              f'pdf_{pdf_id}_{secure_filename(file.filename)}')
                    file.save(stored_path)
                    
                    new_pdf = {
                        'id': pdf_id,
                        'name': file.filename,
                        'path': stored_path
                    }
                    files_data.append(new_pdf)
                    updated_pdfs.append(new_pdf)
            
            # Procesar JSON con el orden de PDFs
            pdfs_order = request.form.get('pdfs_order')
            if pdfs_order:
                pdfs_data = json.loads(pdfs_order)
                # Reordenar según el orden recibido
                ordered_pdfs = []
                for pdf_info in pdfs_data:
                    pdf_id = pdf_info.get('id')
                    pdf_name = pdf_info.get('name')
                    found_pdf = next(
                        (p for p in updated_pdfs if p['id'] == pdf_id or p['name'] == pdf_name),
                        None
                    )
                    if found_pdf:
                        ordered_pdfs.append(found_pdf)
                updated_pdfs = ordered_pdfs
            
            group['pdfs'] = updated_pdfs
        else:
            # Manejo JSON (reordenar/eliminar PDFs o cambiar nombre)
            data = request.get_json() or {}
            
            # Actualizar nombre del grupo si se proporciona
            if 'baseName' in data:
                new_name = data['baseName'].strip()
                if new_name:
                    group['baseName'] = new_name
                else:
                    return jsonify({'error': 'El nombre del grupo no puede estar vacío'}), 400
            
            # Actualizar PDFs si se proporcionan
            if 'pdfs' in data:
                files_data = files_storage[session_id]['pdf_files']
                updated_pdfs = []
                
                for pdf_info in data['pdfs']:
                    # Buscar el PDF original por id o name
                    original_pdf = next(
                        (f for f in files_data if f['id'] == pdf_info.get('id') or f['name'] == pdf_info.get('name')),
                        None
                    )
                    if original_pdf:
                        updated_pdfs.append(original_pdf)
                
                group['pdfs'] = updated_pdfs
        
        # Preparar respuesta
        response_group = {
            'id': group['global_id'],
            'baseName': group['baseName'],
            'pdfs': [{'id': pdf['id'], 'name': pdf['name']} for pdf in group['pdfs']]
        }
        
        return jsonify(response_group), 200
        
    except Exception as e:
        return jsonify({'error': f'Error al actualizar el grupo: {str(e)}'}), 500


@app.route('/api/groups/<int:group_id>', methods=['DELETE'])
def delete_group(group_id):
    """Eliminar un grupo"""
    try:
        group, session_id, group_index = find_group(group_id)
        
        if not group:
            return jsonify({'error': 'Grupo no encontrado'}), 404
        
        # Eliminar el grupo de la lista
        groups_storage[session_id].pop(group_index)
        
        return jsonify({'message': 'Grupo eliminado correctamente'}), 200
        
    except Exception as e:
        return jsonify({'error': f'Error al eliminar el grupo: {str(e)}'}), 500


@app.route('/api/download/<int:group_id>', methods=['GET'])
def download_group(group_id):
    """Combinar PDFs de un grupo y descargar como un solo PDF"""
    try:
        group, session_id, _ = find_group(group_id)
        
        if not group:
            return jsonify({'error': 'Grupo no encontrado'}), 404
        
        if not group['pdfs']:
            return jsonify({'error': 'El grupo no tiene PDFs'}), 400
        
        # Combinar PDFs
        merger = PdfMerger()
        
        for pdf_info in group['pdfs']:
            pdf_path = pdf_info['path']
            if os.path.exists(pdf_path):
                merger.append(pdf_path)
        
        # Crear archivo temporal para el PDF combinado
        output_filename = f"{group['baseName']}.pdf"
        output_path = os.path.join(TEMP_FOLDER, f"combined_{session_id}_{group_id}.pdf")
        
        merger.write(output_path)
        merger.close()
        
        if os.path.exists(output_path):
            @after_this_request
            def remove_file(response):
                try:
                    os.remove(output_path)
                except Exception as e:
                    print(f"Error eliminando archivo temporal {output_path}: {e}")
                return response

        return send_file(
            output_path,
            as_attachment=True,
            download_name=output_filename,
            mimetype='application/pdf'
        )
        
    except Exception as e:
        return jsonify({'error': f'Error al combinar PDFs: {str(e)}'}), 500


@app.route('/api/pdf/<int:pdf_id>', methods=['GET'])
def get_pdf(pdf_id):
    """Servir un PDF individual para vista previa"""
    try:
        pdf_file, _ = find_pdf(pdf_id)
        
        if not pdf_file or not os.path.exists(pdf_file['path']):
            return jsonify({'error': 'PDF no encontrado'}), 404
        
        return send_file(
            pdf_file['path'],
            mimetype='application/pdf',
            as_attachment=False
        )
        
    except Exception as e:
        return jsonify({'error': f'Error al servir PDF: {str(e)}'}), 500


@app.route('/api/download-all', methods=['GET'])
def download_all_groups():
    """Descargar todos los grupos de una sesión como un ZIP"""
    try:
        session_id = request.args.get('session_id')
        if not session_id or session_id not in groups_storage:
            return jsonify({'error': 'Sesión no encontrada'}), 404
        
        groups = groups_storage[session_id]
        if not groups:
            return jsonify({'error': 'No hay grupos en esta sesión'}), 400
        
        # Crear archivo ZIP temporal
        zip_path = os.path.join(TEMP_FOLDER, f"facturas_organizadas_{session_id}.zip")
        
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for group in groups:
                if not group['pdfs']:
                    continue
                
                # Combinar PDFs del grupo
                merger = PdfMerger()
                for pdf_info in group['pdfs']:
                    pdf_path = pdf_info['path']
                    if os.path.exists(pdf_path):
                        merger.append(pdf_path)
                
                # Solo crear PDF si hay páginas
                if len(merger.pages) > 0:
                    # Crear PDF temporal para el grupo
                    pdf_filename = f"{group['baseName']}.pdf"
                    temp_pdf_path = os.path.join(TEMP_FOLDER, f"temp_{session_id}_{group['global_id']}.pdf")
                    merger.write(temp_pdf_path)
                    merger.close()
                    
                    # Agregar al ZIP
                    zip_file.write(temp_pdf_path, pdf_filename)
                    
                    # Limpiar PDF temporal
                    os.remove(temp_pdf_path)
                else:
                    merger.close()
        
        if os.path.exists(zip_path):
            @after_this_request
            def remove_zip(response):
                try:
                    os.remove(zip_path)
                except Exception as e:
                    print(f"Error eliminando ZIP temporal {zip_path}: {e}")
                return response

        return send_file(
            zip_path,
            as_attachment=True,
            download_name="Facturas organizadas.zip",
            mimetype='application/octet-stream'
        )
        
    except Exception as e:
        return jsonify({'error': f'Error al crear ZIP: {str(e)}'}), 500


@app.route('/api/groups', methods=['GET', 'POST'])
def handle_groups():
    """Obtener todos los grupos de una sesión o crear un nuevo grupo"""
    if request.method == 'GET':
        try:
            session_id = request.args.get('session_id')
            if not session_id or session_id not in groups_storage:
                return jsonify({'error': 'Sesión no encontrada'}), 404
            
            groups = groups_storage[session_id]
            response_groups = []
            
            for group in groups:
                response_groups.append({
                    'id': group.get('global_id', group['id']),
                    'baseName': group['baseName'],
                    'created_by': group.get('created_by', 'auto'),
                    'pdfs': [{'id': pdf['id'], 'name': pdf['name']} for pdf in group['pdfs']]
                })
            
            return jsonify({'groups': response_groups}), 200
            
        except Exception as e:
            return jsonify({'error': f'Error al obtener grupos: {str(e)}'}), 500
    
    elif request.method == 'POST':
        """Crear un nuevo grupo vacío"""
        try:
            data = request.get_json()
            if not data:
                return jsonify({'error': 'No se proporcionaron datos'}), 400
            
            base_name = data.get('baseName', '').strip()
            if not base_name:
                return jsonify({'error': 'El nombre del grupo no puede estar vacío'}), 400
            
            # Intentar usar una sesión existente si hay grupos, sino crear una nueva
            session_id = None
            if groups_storage:
                # Usar la primera sesión disponible (o la más reciente)
                session_id = list(groups_storage.keys())[0]
            else:
                # Crear una nueva sesión
                session_id = str(uuid.uuid4())
                temp_dir = os.path.join(TEMP_FOLDER, session_id)
                os.makedirs(temp_dir, exist_ok=True)
                groups_storage[session_id] = []
                files_storage[session_id] = {
                    'temp_dir': temp_dir,
                    'pdf_files': []
                }
            
            # Crear nuevo grupo
            global current_group_id
            current_group_id += 1
            
            new_group = {
                'id': len(groups_storage[session_id]) + 1,
                'global_id': current_group_id,
                'baseName': base_name,
                'pdfs': [],
                'session_id': session_id,
                'created_by': 'manual'
            }
            
            # Agregar el grupo a la sesión
            groups_storage[session_id].append(new_group)
            
            # Preparar respuesta
            response_group = {
                'id': new_group['global_id'],
                'baseName': new_group['baseName'],
                'pdfs': []
            }
            
            return jsonify(response_group), 201
            
        except Exception as e:
            return jsonify({'error': f'Error al crear el grupo: {str(e)}'}), 500


if __name__ == '__main__':
    print("\n" + "="*50)
    print("  BACKEND - Organizador de Facturas")
    print("="*50)
    print(f"  Servidor iniciado en: http://localhost:5000")
    print("="*50)
    print("\n  IMPORTANTE: No cierres esta ventana mientras uses la aplicación")
    print("  Presiona Ctrl+C para detener el servidor\n")
    app.run(debug=True, port=5000, host='127.0.0.1')

