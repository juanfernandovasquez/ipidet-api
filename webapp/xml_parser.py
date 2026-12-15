"""
Parser de facturas electrónicas SUNAT (UBL 2.1).
Soporta: Factura (01), Boleta (03) y Nota de Crédito (07). La Nota de Débito (08) se reconoce
como «nota_debito» para rechazarla con un mensaje claro: aún no se registra en la plataforma.
"""
import re
import xml.etree.ElementTree as ET

_MEMBER_RE = re.compile(r'^(IPIDET-\d+)', re.IGNORECASE)

_NS = {
    'cbc': 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2',
    'cac': 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2',
    'ext': 'urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2',
}

_TIPO_MAP = {'01': 'factura', '03': 'boleta'}


def _txt(el, path: str) -> str:
    if el is None:
        return ''
    node = el.find(path, _NS)
    return node.text.strip() if node is not None and node.text else ''


def _float(s: str) -> float:
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


def _tipo_from_numero(numero: str) -> str:
    prefix = (numero or '').upper()[:1]
    return 'factura' if prefix == 'F' else 'boleta' if prefix == 'B' else 'factura'


def parse_sunat_xml(content: bytes) -> dict:
    """
    Parsea XML de comprobante electrónico SUNAT.
    Retorna dict con: numero, tipo, fecha_emision, ruc_empresa, razon_social,
                      monto_total, items, emisor_ruc, emisor_nombre.
    Lanza ValueError si el XML es inválido o no tiene número.
    """
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        raise ValueError(f"XML inválido: {e}")

    # Tag sin namespace para detectar tipo de documento
    raw_tag = root.tag.split('}')[1] if '}' in root.tag else root.tag

    numero     = _txt(root, 'cbc:ID')
    fecha      = _txt(root, 'cbc:IssueDate')
    tipo_code  = _txt(root, 'cbc:InvoiceTypeCode')
    # Una nota no trae InvoiceTypeCode y su serie (FC01, BC01, E001…) no dice qué es: se mira el tag raíz.
    if raw_tag == 'CreditNote':
        tipo = 'nota_credito'
    elif raw_tag == 'DebitNote':
        tipo = 'nota_debito'
    else:
        tipo = _TIPO_MAP.get(tipo_code) or _tipo_from_numero(numero)

    # Documento que modifica la nota y motivo (catálogo 09 de SUNAT)
    ref = root.find('cac:BillingReference/cac:InvoiceDocumentReference', _NS)
    ref_numero    = _txt(ref, 'cbc:ID')
    ref_tipo      = _TIPO_MAP.get(_txt(ref, 'cbc:DocumentTypeCode'), '')
    discrepancia  = root.find('cac:DiscrepancyResponse', _NS)
    motivo_codigo = _txt(discrepancia, 'cbc:ResponseCode')
    motivo        = _txt(discrepancia, 'cbc:Description')

    # Emisor (IPIDET)
    emisor = root.find('cac:AccountingSupplierParty/cac:Party', _NS)
    emisor_ruc    = (_txt(emisor, 'cac:PartyTaxScheme/cbc:CompanyID')
                     or _txt(emisor, 'cac:PartyIdentification/cbc:ID'))
    emisor_nombre = _txt(emisor, 'cac:PartyLegalEntity/cbc:RegistrationName')

    # Receptor (empresa o persona natural)
    receptor     = root.find('cac:AccountingCustomerParty/cac:Party', _NS)
    ruc_empresa  = _txt(receptor, 'cac:PartyTaxScheme/cbc:CompanyID')
    razon_social = _txt(receptor, 'cac:PartyLegalEntity/cbc:RegistrationName')
    if not razon_social:
        razon_social = _txt(receptor, 'cac:PartyName/cbc:Name')
    if not ruc_empresa:
        # Boleta: puede traer DNI en PartyIdentification
        ruc_empresa = _txt(receptor, 'cac:PartyIdentification/cbc:ID')

    monto_total = _float(_txt(root, 'cac:LegalMonetaryTotal/cbc:PayableAmount'))

    # Líneas según tipo de documento
    if raw_tag == 'CreditNote':
        line_tag = 'cac:CreditNoteLine'
        qty_tag  = 'cbc:CreditedQuantity'
    elif raw_tag == 'DebitNote':
        line_tag = 'cac:DebitNoteLine'
        qty_tag  = 'cbc:DebitedQuantity'
    else:
        line_tag = 'cac:InvoiceLine'
        qty_tag  = 'cbc:InvoicedQuantity'

    items = []
    for line in root.findall(line_tag, _NS):
        desc     = _txt(line, 'cac:Item/cbc:Description')
        subtotal = _float(_txt(line, 'cbc:LineExtensionAmount'))
        # LineExtensionAmount viene sin IGV; en la plataforma el monto de una línea es el precio final.
        afect, tasa, igv_linea = None, None, 0.0
        for sub in line.findall('cac:TaxTotal/cac:TaxSubtotal', _NS):
            cod = _txt(sub, 'cac:TaxCategory/cbc:TaxExemptionReasonCode')
            if cod:     # solo el IGV trae código del catálogo 07
                afect = cod if cod in ('10', '20', '30') else None
                if cod == '10':
                    igv_linea = _float(_txt(sub, 'cbc:TaxAmount'))
                    tasa = _float(_txt(sub, 'cac:TaxCategory/cbc:Percent')) or None
        if afect is None:
            igv_linea = _float(_txt(line, 'cac:TaxTotal/cbc:TaxAmount'))
            afect = '10' if igv_linea else None
        price    = _float(_txt(line, 'cac:Price/cbc:PriceAmount'))
        qty_node = line.find(qty_tag, _NS)
        qty      = _float(qty_node.text if qty_node is not None else '1')
        # Código interno del producto (SellersItemIdentification)
        codigo_sunat = _txt(line, 'cac:Item/cac:SellersItemIdentification/cbc:ID')
        # Auto-detectar member_id si la descripción empieza con IPIDET-XXXX
        m = _MEMBER_RE.match(desc)
        member_id = m.group(1).upper() if m else None
        linea = {'tipo_afectacion': afect} if afect else {}
        if afect == '10' and tasa:
            linea['tasa_igv'] = tasa
        items.append({
            **linea,
            'producto_nombre': desc,
            'codigo_sunat':    codigo_sunat,
            'cantidad':        qty,
            'precio_unitario': price,
            'monto':           round(subtotal + igv_linea, 2),
            'member_id':       member_id,
        })

    # Totales oficiales del documento, por tributo: 1000 IGV, 9997 exonerado, 9998 inafecto.
    bases, igv_total = {}, 0.0
    for sub in root.findall('cac:TaxTotal/cac:TaxSubtotal', _NS):
        esquema = _txt(sub, 'cac:TaxCategory/cac:TaxScheme/cbc:ID')
        bases[esquema] = bases.get(esquema, 0.0) + _float(_txt(sub, 'cbc:TaxableAmount'))
        if esquema == '1000':
            igv_total += _float(_txt(sub, 'cbc:TaxAmount'))
    tributos = None
    if any(k in bases for k in ('1000', '9997', '9998')):
        tasas = {i['tasa_igv'] for i in items if i.get('tasa_igv')}
        tributos = {'gravadas': round(bases.get('1000', 0.0), 2), 'exoneradas': round(bases.get('9997', 0.0), 2),
                    'inafectas': round(bases.get('9998', 0.0), 2), 'igv': round(igv_total, 2),
                    'valor_venta': round(monto_total - igv_total, 2), 'total': round(monto_total, 2),
                    'tasa': next(iter(tasas)) if len(tasas) == 1 else None}

    # Forma de pago (RS 193-2020): cac:PaymentTerms con cbc:ID «FormaPago». «Contado», o «Credito» (monto neto
    # pendiente) más una «Cuota001», «Cuota002»… con su monto y fecha de vencimiento.
    forma_pago, pendiente, cuotas = '', None, []
    for pt in root.findall('cac:PaymentTerms', _NS):
        if _txt(pt, 'cbc:ID').lower() != 'formapago':
            continue
        medio = _txt(pt, 'cbc:PaymentMeansID')
        if medio.lower() == 'contado':
            forma_pago = 'contado'
        elif medio.lower() == 'credito':
            forma_pago = 'credito'
            pendiente = _float(_txt(pt, 'cbc:Amount'))
        elif medio.lower().startswith('cuota'):
            cuotas.append({'numero': int(re.sub(r'\D', '', medio) or len(cuotas) + 1),
                           'monto': _float(_txt(pt, 'cbc:Amount')), 'fecha_venc': _txt(pt, 'cbc:PaymentDueDate')})
    cuotas.sort(key=lambda c: (c['numero'], c['fecha_venc']))
    if cuotas and not forma_pago:
        forma_pago = 'credito'

    # Otros datos que trae el documento
    orden_compra = _txt(root, 'cac:OrderReference/cbc:ID')
    notas = [n.text.strip() for n in root.findall('cbc:Note', _NS)
             if n.text and n.text.strip() and n.get('languageLocaleID') != '1000']   # 1000 = monto en letras

    return {
        'forma_pago':    forma_pago,
        'monto_pendiente': pendiente,
        'cuotas':        cuotas,
        'fecha_vencimiento': _txt(root, 'cbc:DueDate') or (cuotas[-1]['fecha_venc'] if cuotas else ''),
        'moneda':        _txt(root, 'cbc:DocumentCurrencyCode') or 'PEN',
        'orden_compra':  orden_compra,
        'notas':         notas,
        'tributos':      tributos,
        'numero':        numero,
        'tipo':          tipo,
        'fecha_emision': fecha,
        'ruc_empresa':   ruc_empresa,
        'razon_social':  razon_social,
        'monto_total':   monto_total,
        'items':         items,
        'emisor_ruc':    emisor_ruc,
        'emisor_nombre': emisor_nombre,
        'ref_numero':    ref_numero,
        'ref_tipo':      ref_tipo,
        'motivo_codigo': motivo_codigo,
        'motivo':        motivo,
    }
