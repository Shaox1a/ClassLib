from io import BytesIO
from urllib.parse import quote
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.urls import reverse
from accounts.models import User
from .models import File, Folder
from . import kodo


@override_settings(KODO_BUCKET='classlib-test')
class KodoFileDeliveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='reader')
        folder = Folder.objects.create(name='资料')
        self.doc = File.objects.create(folder=folder, uploader=self.user, name='原图.jpg',
                                       mime_type='image/jpeg', storage_key='opaque-key', size=6)
        self.client.force_login(self.user)
        self.download = reverse('library:file_download', args=[self.doc.pk])
        self.preview = reverse('library:file_preview', args=[self.doc.pk])

    @patch('library.kodo.image_url', return_value='https://example.com/signed-image')
    def test_image_preview_checks_permissions_before_signing(self, sign):
        response = self.client.get(self.preview)
        self.assertEqual(response['Location'], sign.return_value)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['Referrer-Policy'], 'no-referrer')
        group = self.user.permission_group
        group.can_download = False
        group.save()
        self.assertEqual(self.client.get(self.preview).status_code, 403)
        self.assertEqual(self.client.get(self.download).status_code, 403)
        sign.assert_called_once_with('opaque-key')

    @patch('library.kodo.read_object')
    def test_download_streams_with_current_display_name(self, read):
        self.doc.name = '更名 100% (2).jpg'
        self.doc.save()
        body = BytesIO(b'abcdef')
        read.return_value = {'Body': body, 'ContentLength': 6}
        response = self.client.get(self.download)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Disposition'], "attachment; filename*=utf-8''" + quote(self.doc.name))
        self.assertEqual(response['Content-Length'], '6')
        self.assertEqual(b''.join(response.streaming_content), b'abcdef')
        self.assertTrue(body.closed)
        read.assert_called_once_with('opaque-key', None)

    @patch('library.kodo.read_object')
    def test_download_serves_requested_range(self, read):
        read.return_value = {'Body': BytesIO(b'def'), 'ContentLength': 3, 'ContentRange': 'bytes 3-5/6'}
        response = self.client.get(self.download, HTTP_RANGE='bytes=3-')
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response['Content-Range'], 'bytes 3-5/6')
        self.assertEqual(b''.join(response.streaming_content), b'def')
        read.assert_called_once_with('opaque-key', 'bytes=3-')
        read.side_effect = kodo.InvalidRange
        response = self.client.get(self.download, HTTP_RANGE='bytes=40-')
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response['Content-Range'], 'bytes */6')


@override_settings(KODO_BUCKET='classlib-test', SUPABASE_URL='')
class KodoUploadTests(TestCase):
    def setUp(self):
        teacher = User.objects.create_user(username='teacher', role=User.Role.TEACHER)
        self.client.force_login(teacher)
        folder = Folder.objects.create(name='资料')
        self.begin = reverse('library:upload_begin', args=[folder.pk])
        self.finish = reverse('library:upload_finish', args=[folder.pk])

    @patch('library.kodo.client')
    def test_parts_and_idempotent_finish(self, get_client):
        s3 = get_client.return_value
        s3.create_multipart_upload.return_value = {'UploadId': 'upload'}
        s3.generate_presigned_url.return_value = 'https://example.org/signed-part'
        result = self.client.post(self.begin, {'name': '学生资料.bin', 'size': 6}).json()
        self.assertEqual(result['provider'], 'kodo')
        ticket = result['ticket']
        self.assertEqual(self.client.post(self.begin, {'ticket': ticket, 'part': 2}).status_code, 400)
        self.assertIn('url', self.client.post(self.begin, {'ticket': ticket, 'part': 1}).json())
        parts = s3.get_paginator.return_value.paginate
        parts.return_value = [{'Parts': [{'PartNumber': 1, 'Size': 5, 'ETag': 'etag'}]}]
        self.assertEqual(self.client.post(self.finish, {'ticket': ticket}).status_code, 400)
        s3.complete_multipart_upload.assert_not_called()
        self.assertFalse(File.objects.exists())
        parts.return_value[0]['Parts'][0]['Size'] = 6
        s3.head_object.return_value = {'ContentLength': 6}
        for _ in range(2):
            self.assertEqual(self.client.post(self.finish, {'ticket': ticket}).status_code, 200)
        s3.complete_multipart_upload.assert_called_once()
        self.assertEqual(File.objects.get().size, 6)

    @patch('library.kodo.client')
    def test_empty_file(self, get_client):
        ticket = self.client.post(self.begin, {'name': '空文件', 'size': 0}).json()['ticket']
        self.assertEqual(self.client.post(self.finish, {'ticket': ticket}).status_code, 200)
        get_client.return_value.create_multipart_upload.assert_not_called()
        get_client.return_value.put_object.assert_called_once_with(
            Bucket='classlib-test', Key=File.objects.get().storage_key, Body=b'')
