from django.http import JsonResponse
from rest_framework.decorators import api_view
from django.views.decorators.csrf import csrf_exempt
from datetime import datetime
from ...models import Hmsbarcode, HmspatientBilling
from datetime import datetime, timedelta
from django.utils import timezone 
from pymongo import MongoClient
import json
import os
from rest_framework.decorators import api_view, permission_classes
from django.views.decorators.csrf import csrf_exempt
from django.utils.dateparse import parse_datetime
from django.forms.models import model_to_dict
from pyauth.auth import HasRoleAndDataPermission



import re
import requests
from ...models import Hmsbarcode, Hmssamplestatus, CommunicationLog
from pymongo import UpdateOne


def _sync_investbilling_updates(client, billnumber, billing_updates):
    """Mirror sample status changes into HMS.hospital_investbilling and deduct cancelled item prices."""
    if not billnumber or not billing_updates:
        return 0

    billing_collection = client.HMS.hospital_investbilling
    BILLING_STATUS_MAP = {"Outsource": "Outsourced"}

    ops = []
    cancelled_tids = set()
    for test_id, status in billing_updates:
        try:
            tid = int(test_id)
        except (TypeError, ValueError):
            tid = test_id

        billing_status = BILLING_STATUS_MAP.get(status, status)
        tid_candidates = list({tid, str(tid)})

        ops.append(UpdateOne(
            {"investBillNo": billnumber, "item.test_id": {"$in": tid_candidates}},
            {"$set": {"item.$[elem].status": billing_status}},
            array_filters=[{"elem.test_id": {"$in": tid_candidates}}]
        ))

        if billing_status == "Cancelled":
            cancelled_tids.add(str(tid))

    if cancelled_tids:
        bill_doc = billing_collection.find_one({"investBillNo": billnumber})
        if bill_doc:
            cancelled_amount = 0.0
            for item in bill_doc.get("item", []):
                item_tid = item.get("test_id")
                if (
                    item_tid is not None
                    and str(item_tid) in cancelled_tids
                    and item.get("status") != "Cancelled"
                ):
                    try:
                        item_price = float(item.get("price") or 0)
                    except (TypeError, ValueError):
                        item_price = 0.0
                    try:
                        item_qty = float(item.get("quantity") if item.get("quantity") is not None else 1)
                    except (TypeError, ValueError):
                        item_qty = 1.0
                    cancelled_amount += item_price * item_qty

            if cancelled_amount > 0:
                try:
                    current_total = float(bill_doc.get("total") or 0)
                except (TypeError, ValueError):
                    current_total = 0.0
                try:
                    current_final_price = float(bill_doc.get("finalPrice") or 0)
                except (TypeError, ValueError):
                    current_final_price = 0.0

                new_total_val = max(0.0, current_total - cancelled_amount)
                new_final_price_val = max(0.0, current_final_price - cancelled_amount)

                new_total = int(new_total_val) if new_total_val.is_integer() else round(new_total_val, 2)
                new_final_price = f"{new_final_price_val:.2f}"

                ops.append(UpdateOne(
                    {"investBillNo": billnumber},
                    {
                        "$set": {
                            "total": new_total,
                            "finalPrice": new_final_price,
                            "lastmodified_date": timezone.now(),
                        }
                    }
                ))

    if not ops:
        return 0

    result = billing_collection.bulk_write(ops, ordered=True)
    return result.modified_count
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def hms_get_samplepatients_by_date(request):
   
    from_date = request.GET.get('from_date')
    to_date = request.GET.get('to_date')
    single_date = request.GET.get('date')
    
    if not from_date and not single_date:
        return JsonResponse({'error': 'from_date or date parameter is required.'}, status=400)
    
    try:
        if single_date:
            parsed_date = datetime.fromisoformat(single_date)
            from_date_parsed = parsed_date
            to_date_parsed = parsed_date
        else:
            from_date_parsed = datetime.fromisoformat(from_date)
            to_date_parsed = datetime.fromisoformat(to_date) if to_date else from_date_parsed
        
        if to_date_parsed.time() == datetime.min.time():
            to_date_parsed = to_date_parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
        
        # Connect to MongoDB directly (avoids djongo DatabaseError on DateField/JSONField queries)
        client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
        db = client.Diagnostics
        sample_status_collection = db.core_hmssamplestatus
        hms_barcode_collection = db.core_hmsbarcode
        test_details_collection = db.core_testdetails

        date_filter = {
            "date": {
                "$gte": from_date_parsed,
                "$lte": to_date_parsed + timedelta(days=1),
            }
        }

        # Get Hmssamplestatus records for the date range
        sample_status_records = list(
            sample_status_collection.find(
                date_filter,
                {"_id": 0, "barcode": 1, "testdetails": 1},
            )
        )

        # Track test status by barcode and test_id
        completed_samples = set()
        pending_samples = set()

        for rec in sample_status_records:
            barcode = rec.get('barcode')
            testdetails = rec.get('testdetails')
            if isinstance(testdetails, str):
                try:
                    testdetails = json.loads(testdetails)
                except json.JSONDecodeError:
                    continue

            if not isinstance(testdetails, list):
                continue

            for test in testdetails:
                if not isinstance(test, dict):
                    continue
                # Use test_id instead of testname for more accurate tracking
                test_key = (barcode, test.get('test_id', ''))
                if test.get('samplestatus') in ["Pending", "Rejected"]:
                    pending_samples.add(test_key)
                else:
                    # Any other status (Sample Collected, Received, etc.) is considered completed
                    completed_samples.add(test_key)

        # Get patients from core_hmsbarcode with all patient details
        patients = list(
            hms_barcode_collection.find(date_filter).sort([("date", -1), ("barcode", 1)])
        )

        filtered_patients = []
        for patient in patients:
            patient_barcode = patient.get('barcode') or ''
            patient_tests = patient.get('testdetails')
            if isinstance(patient_tests, str):
                try:
                    patient_tests = json.loads(patient_tests)
                except json.JSONDecodeError:
                    continue

            if not isinstance(patient_tests, list):
                continue

            # Filter tests to include only pending or not-in-status tests
            enriched_testdetails = []

            for test in patient_tests:
                if not isinstance(test, dict):
                    continue
                test_id = test.get('test_id')
                test_key = (patient_barcode, test_id)

                # Include test only if it's pending or not in any status
                if (test_key not in completed_samples and test_key not in pending_samples) or \
                   (test_key in pending_samples):

                    if test_id:
                        # Query core_testdetails by test_id (handling int/str types)
                        t_query = {"test_id": test_id}
                        if isinstance(test_id, str) and test_id.isdigit():
                            t_query = {"$or": [{"test_id": test_id}, {"test_id": int(test_id)}]}
                        elif isinstance(test_id, int):
                            t_query = {"$or": [{"test_id": test_id}, {"test_id": str(test_id)}]}

                        test_detail = test_details_collection.find_one(
                            t_query,
                            {
                                "_id": 0,
                                "test_id": 1,
                                "test_name": 1,
                                "department": 1,
                                "collection_container": 1,
                                "parameters": 1,
                                "device_id": 1,
                                "TAT_Time": 1,
                            }
                        )

                        if test_detail:
                            tat_val = test_detail.get('TAT_Time') or ''
                            enriched_test = {
                                **test,
                                'barcode': patient_barcode,
                                'test_name': test_detail.get('test_name', 'N/A'),
                                'department': test_detail.get('department', 'N/A'),
                                'collection_container': test_detail.get('collection_container', 'N/A'),
                                'TAT_Time': tat_val,
                            }
                            enriched_testdetails.append(enriched_test)
                        else:
                            tat_val = test.get('TAT_Time') or test.get('tat_time') or ''
                            enriched_test = {
                                **test,
                                'barcode': patient_barcode,
                                'test_name': test.get('test_name') or test.get('testname') or 'N/A',
                                'department': test.get('department', 'N/A'),
                                'collection_container': test.get('collection_container', 'N/A'),
                                'TAT_Time': tat_val,
                                'tat_time': tat_val
                            }
                            enriched_testdetails.append(enriched_test)

            # Only include patient if they have at least one pending/not-in-status test
            if enriched_testdetails:
                p_date = patient.get('date')
                if isinstance(p_date, datetime):
                    date_str = p_date.date().isoformat()
                elif hasattr(p_date, 'isoformat'):
                    date_str = p_date.isoformat()
                else:
                    date_str = str(p_date or '')

                # Create patient dictionary with all Hmsbarcode model fields
                patient_dict = {
                    'patient_id': patient.get('patient_id') or '',
                    'ipnumber': patient.get('ipnumber') or '',
                    'patientname': patient.get('patientname') or '',
                    'age': patient.get('age') or 0,
                    'age_type': patient.get('age_type') or '',
                    'billnumber': patient.get('billnumber') or '',
                    'gender': patient.get('gender') or '',
                    'phone': patient.get('phone') or '',
                    'barcode': patient_barcode,
                    'opiptype': patient.get('IPOPType') or '',
                    'ref_doctor': patient.get('ref_doctor') or '',
                    'date': date_str,
                    'location_id': patient.get('location_id') or 'hms',
                    'testdetails': enriched_testdetails
                }

                filtered_patients.append(patient_dict)
        
        return JsonResponse({
            'data': filtered_patients,
            'total_count': len(filtered_patients),
            'date_range': {
                'from_date': from_date_parsed.isoformat(),
                'to_date': to_date_parsed.isoformat()
            }
        }, safe=False)
        
    except ValueError as e:
        return JsonResponse({
            'error': f'Invalid date format. Use YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS. Error: {str(e)}'
        }, status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'error': f'An error occurred ({type(e).__name__}): {str(e)}'
        }, status=500)

@api_view(['POST'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def hms_sample_status(request):
    if request.method == 'POST':
        try:
            # Handle different data formats
            if hasattr(request, 'data'):
                data = request.data
            else:
                data = json.loads(request.body)
            print(f"Request Data: {data}")  # For debugging
            # Extract patient data
            employee_id = data.get('auth-user-id')
            date = data.get('date')
            barcode = data.get('barcode')
            testdetails = data.get('testdetails', [])
            # Validate required fields
            required_fields = ['barcode']
            missing_fields = []
            for field in required_fields:
                if not data.get(field):
                    missing_fields.append(field)
            if missing_fields:
                return JsonResponse({
                    'error': f'Missing required fields: {", ".join(missing_fields)}'
                }, status=400)
            # Parse and format date if provided
            if date:
                try:
                    # Handle both date and datetime formats
                    if ' ' in str(date):
                        # If datetime string is provided, extract only the date part
                        date = str(date).split(' ')[0]
                    # Validate date format YYYY-MM-DD
                    from datetime import datetime
                    datetime.strptime(date, '%Y-%m-%d')
                except ValueError:
                    return JsonResponse({
                        'error': 'Invalid date format. Expected YYYY-MM-DD'
                    }, status=400)
            mongo_client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
            diag_db = mongo_client.Diagnostics

            # Check if an entry with the same barcode and date exists
            if date:
                date_start = datetime.strptime(date, '%Y-%m-%d')
                date_end = date_start.replace(hour=23, minute=59, second=59, microsecond=999999)
                existing_query = {"barcode": barcode, "date": {"$gte": date_start, "$lte": date_end}}
            else:
                existing_query = {"barcode": barcode}

            existing_entry = diag_db.core_hmssamplestatus.find_one(existing_query, {"_id": 1})
            if existing_entry:
                return JsonResponse({
                    'error': 'Please change status as Sample Collected',
                    'message': 'Patient ID already exists. Please change status as Sample Collected'
                }, status=409)
            # Process and validate testdetails
            processed_testdetails = []
            cancelled_updates = []
            for test in testdetails:
                # Handle datetime formatting if needed
                samplecollected_time = test.get('samplecollected_time')
                received_time = test.get('received_time')
                rejected_time = test.get('rejected_time')
                cancelled_time = test.get('cancelled_time')
                samplestatus_val = test.get('samplestatus', 'Pending')
                remarks_val = test.get('remarks')

                if samplestatus_val == 'Cancelled' and (not remarks_val or not str(remarks_val).strip()):
                    return JsonResponse({
                        'error': 'Remarks are required for Cancelled status'
                    }, status=400)

                # Parse datetime strings to ensure proper format
                def parse_datetime(dt_string):
                    if dt_string and isinstance(dt_string, str):
                        try:
                            from datetime import datetime
                            # Try to parse the datetime string
                            dt = datetime.strptime(dt_string, '%Y-%m-%d %H:%M:%S')
                            return dt.strftime('%Y-%m-%d %H:%M:%S')
                        except ValueError:
                            return dt_string
                    return dt_string
                processed_test = {
                    'test_id': test.get('test_id'),
                    'samplestatus': samplestatus_val,
                    'samplecollected_time': parse_datetime(samplecollected_time),
                    'received_time': parse_datetime(received_time),
                    'rejected_time': parse_datetime(rejected_time),
                    'cancelled_time': parse_datetime(cancelled_time),
                    'collectd_by': test.get('collectd_by'),
                    'received_by': test.get('received_by'),
                    'rejected_by': test.get('rejected_by'),
                    'cancelled_by': test.get('cancelled_by'),
                    'remarks': str(remarks_val).strip() if samplestatus_val == 'Cancelled' else remarks_val,
                }
                processed_testdetails.append(processed_test)
                if samplestatus_val == 'Cancelled' and test.get('test_id') is not None:
                    cancelled_updates.append((test.get('test_id'), 'Cancelled'))

            # Save the new entry directly via PyMongo
            date_obj = (
                datetime.strptime(date, '%Y-%m-%d')
                if date
                else timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
            )
            diag_db.core_hmssamplestatus.insert_one({
                'created_by': employee_id,
                'created_date': timezone.now(),
                'lastmodified_by': None,
                'lastmodified_date': None,
                'barcode': barcode,
                'date': date_obj,
                'testdetails': json.dumps(processed_testdetails),
                'location_id': 'hms',
            })

            billing_items_updated = 0
            if cancelled_updates:
                billnumber = data.get('billnumber')
                if not billnumber:
                    barcode_doc = diag_db.core_hmsbarcode.find_one(
                        {"barcode": barcode}, {"billnumber": 1}
                    )
                    billnumber = barcode_doc.get('billnumber') if barcode_doc else None
                if billnumber:
                    billing_items_updated = _sync_investbilling_updates(
                        mongo_client, billnumber, cancelled_updates
                    )

            try:
                trigger_tat_whatsapp_notification(barcode, processed_testdetails)
            except Exception as wa_err:
                print(f"[TAT WA] Error triggering notification: {wa_err}")

            return JsonResponse({
                'message': 'Data saved successfully',
                'billing_items_updated': billing_items_updated,
                'saved_data': {
                    'barcode': barcode,
                    'testdetails_count': len(processed_testdetails),
                    'testdetails': processed_testdetails
                }
            }, status=201)
        except KeyError as e:
            return JsonResponse({'error': f'Missing key: {str(e)}'}, status=400)
        except Exception as e:
            print(f"Error saving sample status: {str(e)}")  # For debugging
            import traceback
            traceback.print_exc()  # Print full stack trace for debugging
            return JsonResponse({'error': f'{type(e).__name__}: {str(e)}' if str(e) == '' else str(e)}, status=400)
    return JsonResponse({'error': 'Invalid request method'}, status=405)


@api_view(['PATCH'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def hms_patch_sample_status(request, barcode):
    from django.utils import timezone
    
    client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
    db = client.Diagnostics
    collection = db.core_hmssamplestatus
    
    if request.method == 'PATCH':
        try:
            if hasattr(request, 'data'):
                data = request.data
            else:
                data = json.loads(request.body)
            
            employee_id = data.get('auth-user-id')
            
            if 'testdetails' not in data:
                return JsonResponse({'error': 'testdetails field is required'}, status=400)
            
            updates = data['testdetails']
            
            if not isinstance(updates, list) or len(updates) == 0:
                return JsonResponse({'error': 'testdetails must be a non-empty array'}, status=400)
            
            patient_doc = collection.find_one({"barcode": barcode})
            if not patient_doc:
                return JsonResponse({'error': 'No patient found with the given barcode'}, status=404)
            
            testdetails = patient_doc.get('testdetails', [])
            if isinstance(testdetails, str):
                try:
                    testdetails = json.loads(testdetails)
                except json.JSONDecodeError:
                    return JsonResponse({'error': 'Invalid testdetails format'}, status=400)
            
            if not isinstance(testdetails, list):
                return JsonResponse({'error': 'testdetails is not in the correct format'}, status=400)
            
            # ✅ Build lookup map of only the test_ids sent in the request
            updates_map = {str(u.get('test_id')): u for u in updates if u.get('test_id') is not None}
            
            updated_count = 0
            test_ids_updated = []
            cancelled_updates = []
            
            for existing_test in testdetails:
                if not isinstance(existing_test, dict):
                    continue
                
                test_id = existing_test.get('test_id')
                
                # ✅ Skip tests NOT in the request — leave them completely untouched
                if test_id is None or str(test_id) not in updates_map:
                    continue
                
                matching_update = updates_map[str(test_id)]
                new_status = matching_update.get('samplestatus')
                current_status = existing_test.get('samplestatus')
                
                if new_status and new_status != current_status:
                    ist_time = timezone.now().astimezone(timezone.get_current_timezone())
                    formatted_time = ist_time.strftime('%Y-%m-%d %H:%M:%S')
                    
                    if new_status == 'Sample Collected':
                        existing_test['samplestatus'] = new_status
                        existing_test['samplecollected_time'] = matching_update.get('samplecollected_time', formatted_time)
                        existing_test['collectd_by'] = matching_update.get('collectd_by')
                        updated_count += 1
                        test_ids_updated.append(test_id)
                        
                    elif new_status == 'Pending':
                        existing_test['samplestatus'] = new_status
                        existing_test['samplecollected_time'] = None
                        existing_test['collectd_by'] = None
                        updated_count += 1
                        test_ids_updated.append(test_id)

                    elif new_status == 'Cancelled':
                        remarks_val = matching_update.get('remarks')
                        if not remarks_val or not str(remarks_val).strip():
                            return JsonResponse({'error': 'Remarks are required for Cancelled status'}, status=400)
                        existing_test['samplestatus'] = new_status
                        existing_test['cancelled_time'] = matching_update.get('cancelled_time') or formatted_time
                        existing_test['cancelled_by'] = matching_update.get('cancelled_by') or employee_id
                        existing_test['remarks'] = str(remarks_val).strip()
                        updated_count += 1
                        test_ids_updated.append(test_id)
                        cancelled_updates.append((test_id, 'Cancelled'))
            
            if updated_count == 0:
                return JsonResponse({'error': 'No matching test_id found or no changes were made'}, status=400)
            
            update_data = {
                "testdetails": json.dumps(testdetails),  # ✅ Save original array (mutated in-place)
                "lastmodified_date": timezone.now()
            }
            if employee_id:
                update_data["lastmodified_by"] = employee_id
            
            result = collection.update_one(
                {"_id": patient_doc['_id']},
                {"$set": update_data}
            )
            
            if result.modified_count > 0:
                billing_items_updated = 0
                if cancelled_updates:
                    billnumber = data.get('billnumber')
                    if not billnumber:
                        barcode_doc = db.core_hmsbarcode.find_one(
                            {"barcode": barcode}, {"billnumber": 1}
                        )
                        billnumber = barcode_doc.get('billnumber') if barcode_doc else None
                    if billnumber:
                        billing_items_updated = _sync_investbilling_updates(
                            client, billnumber, cancelled_updates
                        )

                try:
                    trigger_tat_whatsapp_notification(barcode, testdetails)
                except Exception as wa_err:
                    print(f"[TAT WA] Error triggering notification: {wa_err}")

                return JsonResponse({
                    'message': f'Successfully updated {updated_count} test(s) for barcode {barcode}',
                    'updated_count': updated_count,
                    'test_ids_updated': test_ids_updated,
                    'billing_items_updated': billing_items_updated
                }, status=200)
            else:
                return JsonResponse({'error': 'No changes were made to the database'}, status=400)
                
        except KeyError as e:
            return JsonResponse({'error': f'Missing required field: {str(e)}'}, status=400)
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
    
    return JsonResponse({'error': 'Invalid request method'}, status=405)

from django.utils.timezone import make_aware
@api_view(['GET'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def hms_get_sample_collected(request):
    """
    Get sample collected patients from Hmssamplestatus.
    Fetches patient details directly from Hmsbarcode model and test details from core_testdetails.
    """
    if request.method == "GET":
        try:
            # Get date parameters from query string
            from_date = request.GET.get('from_date')
            to_date = request.GET.get('to_date')
            
            # Connect to MongoDB directly (avoids djongo DatabaseError)
            client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
            db = client.Diagnostics
            test_details_collection = db.core_testdetails

            date_cond = {}
            if from_date:
                try:
                    from_date_obj = datetime.strptime(from_date, '%Y-%m-%d')
                    date_cond["$gte"] = datetime.combine(from_date_obj, datetime.min.time())
                except ValueError:
                    return JsonResponse({"error": "Invalid from_date format. Use YYYY-MM-DD"}, status=400)

            if to_date:
                try:
                    to_date_obj = datetime.strptime(to_date, '%Y-%m-%d')
                    date_cond["$lte"] = datetime.combine(to_date_obj, datetime.max.time())
                except ValueError:
                    return JsonResponse({"error": "Invalid to_date format. Use YYYY-MM-DD"}, status=400)

            query_filter = {"date": date_cond} if date_cond else {}
            samples = list(db.core_hmssamplestatus.find(query_filter))

            patient_data = {}

            # Prepare the data grouped by patient
            for sample in samples:
                sample_barcode = sample.get("barcode") or ""
                raw_td = sample.get("testdetails")
                if isinstance(raw_td, str):
                    try:
                        test_details = json.loads(raw_td)
                    except json.JSONDecodeError:
                        continue
                else:
                    test_details = raw_td

                if not isinstance(test_details, list):
                    continue

                # Filter test details based on samplestatus only
                for detail in test_details:
                    if not isinstance(detail, dict):
                        continue
                    if detail.get("samplestatus") == "Sample Collected":
                        # Create unique key for patient
                        patient_key = sample_barcode

                        # If patient is not already in the dictionary, fetch from core_hmsbarcode
                        if patient_key not in patient_data:
                            s_date = sample.get("date")
                            if isinstance(s_date, datetime):
                                s_date_val = s_date.date()
                            else:
                                s_date_val = s_date

                            hms_barcode = db.core_hmsbarcode.find_one({"barcode": sample_barcode})
                            if hms_barcode:
                                patient_data[patient_key] = {
                                    "date": s_date_val,
                                    "patient_id": hms_barcode.get("patient_id") or '',
                                    "ipnumber": hms_barcode.get("ipnumber") or '',
                                    "patientname": hms_barcode.get("patientname") or '',
                                    "barcode": hms_barcode.get("barcode") or '',
                                    "age": hms_barcode.get("age") or 0,
                                    "age_type": hms_barcode.get("age_type") or '',
                                    "gender": hms_barcode.get("gender") or '',
                                    "billnumber": hms_barcode.get("billnumber") or '',
                                    "opiptype": hms_barcode.get("IPOPType") or '',
                                    "ref_doctor": hms_barcode.get("ref_doctor") or '',
                                    "location_id": hms_barcode.get("location_id") or '',
                                    "testdetails": []
                                }
                            else:
                                patient_data[patient_key] = {
                                    "date": s_date_val,
                                    "patient_id": "",
                                    "ipnumber": "",
                                    "patientname": "",
                                    "barcode": sample_barcode,
                                    "age": 0,
                                    "age_type": "",
                                    "gender": "",
                                    "billnumber": "",
                                    "opiptype": "",
                                    "ref_doctor": "",
                                    "location_id": "",
                                    "testdetails": []
                                }
                        
                        # Get enriched test details from MongoDB core_testdetails
                        test_id = detail.get("test_id")
                        enriched_test = None
                        
                        if test_id:
                            # Query core_testdetails by test_id
                            t_query = {"test_id": test_id}
                            if isinstance(test_id, str) and test_id.isdigit():
                                t_query = {"$or": [{"test_id": test_id}, {"test_id": int(test_id)}]}
                            elif isinstance(test_id, int):
                                t_query = {"$or": [{"test_id": test_id}, {"test_id": str(test_id)}]}

                            test_detail = test_details_collection.find_one(
                                t_query,
                                {
                                    "_id": 0,
                                    "test_id": 1,
                                    "test_name": 1,
                                    "department": 1,
                                    "collection_container": 1,
                                    "parameters": 1,
                                    "device_id": 1,
                                    "TAT_Time": 1,
                                }
                            )
                            
                            if test_detail:
                                tat_val = test_detail.get('TAT_Time') or "N/A"
                                enriched_test = {
                                    "test_id": test_id,
                                    "test_name": test_detail.get('test_name', "N/A"),
                                    "container": test_detail.get('collection_container', "N/A"),
                                    "department": test_detail.get('department', "N/A"),
                                    "collectd_by": detail.get("collectd_by", "N/A"),
                                    "samplestatus": detail.get("samplestatus", "N/A"),
                                    "samplecollected_time": detail.get("samplecollected_time", "N/A"),
                                    "TAT_Time": tat_val,
                                }
                                
                           
                        # Append the enriched test details
                        patient_data[patient_key]["testdetails"].append(enriched_test)
            
            # Convert the dictionary to a list
            data = list(patient_data.values())
            
            # Return the filtered data as a response
            return JsonResponse({
                "data": data,
                "filters_applied": {
                    "from_date": from_date,
                    "to_date": to_date,
                    "total_records": len(data)
                }
            }, safe=False)
            
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

from pymongo import MongoClient, UpdateOne

@api_view(['PUT'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def hms_update_sample_collected(request, barcode):
    try:
        client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
        db = client.Diagnostics
        collection = db.core_hmssamplestatus

        # HMS database / billing collection
        hms_db = client.HMS
        billing_collection = hms_db.hospital_investbilling

        body = request.data if hasattr(request, 'data') else json.loads(request.body)
        updates = body.get("updates", [])
        barcode = body.get("barcode")
        billnumber = body.get("billnumber")

        if not updates:
            return JsonResponse({"error": "Updates are required"}, status=400)
        if not barcode:
            return JsonResponse({"error": "barcode is required"}, status=400)
        if not billnumber:
            return JsonResponse({"error": "billnumber is required"}, status=400)

        record = collection.find_one({"barcode": barcode})
        if not record:
            return JsonResponse({"error": "Sample not found"}, status=404)

        record_id = record["_id"]
        testdetails = json.loads(record.get("testdetails", "[]"))

        from django.utils import timezone
        import pytz
        ist_timezone = pytz.timezone('Asia/Kolkata')
        current_time = timezone.now().astimezone(ist_timezone)
        formatted_time = current_time.strftime('%Y-%m-%d %H:%M:%S')

        # collect (test_id, status) pairs to mirror into billing
        billing_updates = []

        for update in updates:
            test_id = update.get("test_id")
            new_status = update.get("samplestatus")
            received_by = update.get("received_by")
            rejected_by = update.get("rejected_by")
            outsourced_by = update.get("outsourced_by")
            outsource_lab = update.get("outsource_lab")
            remarks = update.get("remarks")

            if test_id is None or new_status is None:
                return JsonResponse({"error": "test_id and samplestatus are required"}, status=400)

            test_entry = next((t for t in testdetails if t.get("test_id") == test_id), None)
            if not test_entry:
                return JsonResponse({"error": f"Test with id {test_id} not found"}, status=404)

            test_entry['samplestatus'] = new_status
            if new_status == "Received":
                test_entry['received_time'] = formatted_time
                test_entry['received_by'] = received_by
            elif new_status == "Rejected":
                test_entry['rejected_time'] = formatted_time
                test_entry['rejected_by'] = rejected_by
                test_entry['remarks'] = remarks
            elif new_status == "Outsource":
                test_entry['outsourced_time'] = formatted_time
                test_entry['outsourced_by'] = outsourced_by
                test_entry['outsource_lab'] = outsource_lab

            billing_updates.append((test_id, new_status))

        # ===== Save sample status =====
        collection.update_one(
            {"_id": record_id},
            {"$set": {"testdetails": json.dumps(testdetails)}}
        )

        # ===== Mirror status into HMS.hospital_investbilling =====
        # Only "Outsource" is stored differently in billing
        BILLING_STATUS_MAP = {"Outsource": "Outsourced"}

        ops = []
        for test_id, status in billing_updates:
            try:
                tid = int(test_id)
            except (TypeError, ValueError):
                tid = test_id

            billing_status = BILLING_STATUS_MAP.get(status, status)

            ops.append(UpdateOne(
                {"investBillNo": billnumber, "item.test_id": tid},
                {"$set": {"item.$[elem].status": billing_status}},
                array_filters=[{"elem.test_id": tid}]
            ))

        billing_modified = 0
        if ops:
            result = billing_collection.bulk_write(ops, ordered=False)
            billing_modified = result.modified_count

        return JsonResponse({
            "message": "Sample status updated successfully",
            "billing_items_updated": billing_modified
        }, status=200)

    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    
@api_view(['GET'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def hms_check_sample_status(request, barcode):
    if request.method == 'GET':
        try:
            # Check if an entry exists for this barcode
            client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
            existing_entry = client.Diagnostics.core_hmssamplestatus.find_one(
                {"barcode": barcode}, {"_id": 1}
            )
            
            if existing_entry:
                return JsonResponse({
                    'exists': True,
                    'message': 'Sample status data exists for this barcode'
                }, status=200)
            else:
                return JsonResponse({
                    'exists': False,
                    'message': 'No sample status data found for this barcode'
                }, status=200)
                
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)


# @api_view(['GET', 'POST'])
# @csrf_exempt
# # @permission_classes([HasRoleAndDataPermission])
# def get_sample_tat_comm_logs(request):
#     """
#     Fetches communication log entries specifically from the 'sample_TAT_comm_log' MongoDB collection.
#     """
#     try:
#         client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
#         db = client["Diagnostics"]
#         tat_comm_log = db["sample_TAT_comm_log"]

#         logs = list(tat_comm_log.find({}, {"_id": 0}).sort("created_date", -1))
#         return JsonResponse({"success": True, "data": logs})
#     except Exception as e:
#         return JsonResponse({"success": False, "error": str(e)}, status=500)


# def parse_to_datetime(dt_or_str):
#     if not dt_or_str or dt_or_str == 'N/A':
#         return None
#     if isinstance(dt_or_str, datetime):
#         return dt_or_str
#     if isinstance(dt_or_str, str):
#         s = dt_or_str.split('.')[0]
#         for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%d-%m-%Y %H:%M:%S', '%d-%m-%Y %H:%M'):
#             try:
#                 return datetime.strptime(s, fmt)
#             except ValueError:
#                 pass
#         try:
#             return datetime.fromisoformat(s.replace('Z', '+00:00'))
#         except Exception:
#             pass
#     return None


# def format_12hr(dt_obj, include_date=True):
#     if not dt_obj:
#         return 'N/A'
#     if include_date:
#         return dt_obj.strftime('%d-%m-%Y %I:%M %p')
#     return dt_obj.strftime('%I:%M %p')


# def trigger_tat_whatsapp_notification(barcode, testdetails):
#     """
#     Sends WhatsApp notification using 'sh_sample_collection_tat' template
#     and stores communication log in MongoDB collection 'sample_TAT_comm_log'.
#     """
#     try:
#         # Retrieve patient information from Hmsbarcode
#         hms_patient = Hmsbarcode.objects.filter(barcode=barcode).first()
#         patient_id = hms_patient.patient_id if hms_patient else ""
#         patient_name = hms_patient.patientname if hms_patient else "Valued Patient"
#         phone = getattr(hms_patient, 'phone', '') if hms_patient else ""

#         if not phone:
#             print(f"[TAT WA] No phone number found for barcode {barcode}, skipping notification.")
#             return

#         phone_clean = str(phone).strip()
#         if phone_clean.startswith('+'):
#             phone_clean = phone_clean[1:]
#         if not phone_clean.startswith('91'):
#             phone_clean = f"91{phone_clean}"

#         collected_tests = []
#         for t in testdetails:
#             if isinstance(t, dict) and t.get('samplestatus') == 'Sample Collected':
#                 collected_tests.append(t)

#         if not collected_tests:
#             return

#         client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
#         db = client["Diagnostics"]
#         test_details_coll = db.core_testdetails

#         # Get common collection time
#         first_coll_time_raw = collected_tests[0].get('samplecollected_time') or datetime.now()
#         common_coll_dt = parse_to_datetime(first_coll_time_raw) or datetime.now()
#         common_coll_display = format_12hr(common_coll_dt, include_date=True)

#         formatted_lines = []
#         for idx, t in enumerate(collected_tests, 1):
#             t_id = t.get('test_id')
#             t_name = "N/A"
#             tat_str = ""

#             if t_id:
#                 t_query = {"test_id": t_id}
#                 if isinstance(t_id, str) and t_id.isdigit():
#                     t_query = {"$or": [{"test_id": t_id}, {"test_id": int(t_id)}]}
#                 elif isinstance(t_id, int):
#                     t_query = {"$or": [{"test_id": t_id}, {"test_id": str(t_id)}]}

#                 td_doc = test_details_coll.find_one(t_query, {"_id": 0, "test_name": 1, "TAT_Time": 1, "tat_time": 1})
#                 if td_doc:
#                     t_name = td_doc.get('test_name', 'N/A')
#                     tat_str = td_doc.get('TAT_Time') or td_doc.get('tat_time') or ''

#             tat_display = tat_str if tat_str else "N/A"
#             formatted_lines.append(f"{idx}. {t_name} (TAT: {tat_display})")

#         formatted_tests_str = " | ".join(formatted_lines)
#         template_name = "sh_tat_sample_final"
#         template_data = [
#             patient_name,
#             str(patient_id or ""),
#             common_coll_display,
#             formatted_tests_str
#         ]

#         payload = {
#             "to": phone_clean,
#             "type": "template",
#             "templateName": template_name,
#             "templateData": template_data,
#             "category": "UTILITY"
#         }
#         headers = {
#             "Authorization": "Bearer btfy_aa1b818c6473403a74cce7c913007df4af197c22ee4ae0c12019e5f408d93b70",
#             "Content-Type": "application/json"
#         }

#         botify_url = "https://login.botify.in/api/whatsapp/external"
#         r = requests.post(botify_url, headers=headers, json=payload, timeout=20)

#         is_success = r.status_code in [200, 201]
#         status = "Success" if is_success else "Failed"

#         # Log strictly in separate MongoDB collection 'sample_TAT_comm_log'
#         try:
#             tat_comm_log = db["sample_TAT_comm_log"]
#             tat_comm_log.insert_one({
#                 "barcode": barcode,
#                 "patient_id": patient_id,
#                 "patient_name": patient_name,
#                 "type": "WhatsApp",
#                 "recipient": phone_clean,
#                 "template_name": template_name,
#                 "template_data": template_data,
#                 "status": status,
#                 "details": f"Template: {template_name} | Response: {r.text}",
#                 "created_date": datetime.now().isoformat()
#             })
#         except Exception as mongo_err:
#             print(f"Error saving to sample_TAT_comm_log: {mongo_err}")

#     except Exception as e:
#         print(f"Error in trigger_tat_whatsapp_notification: {e}")
