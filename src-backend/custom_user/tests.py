import datetime
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from competition.models import ActivityGoal, Competition
from custom_user.emails.celery_emails import weekly_email
from custom_user.models import CustomUser, RecalcRequest
from custom_user.point_recalc import Scorer, recalc_points
from workouts.models import Workout


class RecalcPointsTest(TestCase):
    """ points_capped after workouts were added or changed one after the other """

    def setUp(self):
        for task in ('custom_user.point_recalc.recalc_points', 'custom_user.models.welcome_email'):
            patcher = mock.patch(f'{task}.apply_async')
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

        self.user = CustomUser.objects.create(email='user@example.com', first_name='Test', last_name='User')
        self.competition = Competition.objects.create(
            owner=self.user,
            name='Test',
            start_date=datetime.date(2026, 6, 1),
            end_date=datetime.date(2026, 6, 30),
        )
        self.competition.activitygoal_set.all().delete()

    def add_goal(self, **kwargs):
        # 1 minute is 1 point
        return ActivityGoal.objects.create(competition=self.competition, name='Exercise', metric='min', goal=100, **kwargs)

    def add_workout(self, day, hour, minutes):
        workout = Workout.objects.create(
            user=self.user,
            sport_type='Run',
            start_datetime=datetime.datetime(2026, 6, day, hour, tzinfo=datetime.timezone.utc),
            duration=datetime.timedelta(minutes=minutes),
            intensity_category=2,
        )
        recalc_points()
        return workout

    def points(self, goal):
        points = goal.points_set.order_by('workout__start_datetime').values_list('points_capped', flat=True)
        return [round(float(i)) for i in points]

    def test_max_per_day(self):
        goal = self.add_goal(max_per_day=60)
        self.add_workout(day=2, hour=8, minutes=45)
        self.add_workout(day=2, hour=18, minutes=45)
        self.add_workout(day=3, hour=8, minutes=45)
        self.assertEqual(self.points(goal), [45, 15, 45])

    def test_min_per_day(self):
        goal = self.add_goal(min_per_day=60)
        self.add_workout(day=2, hour=8, minutes=45)
        self.add_workout(day=2, hour=18, minutes=45)
        self.assertEqual(self.points(goal), [0, 30])

    def test_max_per_week(self):
        goal = self.add_goal(max_per_week=100)
        # 1 June 2026 is a Monday
        self.add_workout(day=1, hour=8, minutes=60)
        self.add_workout(day=7, hour=18, minutes=60)
        self.add_workout(day=8, hour=8, minutes=60)
        self.assertEqual(self.points(goal), [60, 40, 60])

    def test_workout_added_during_a_recalc(self):
        goal = self.add_goal(max_per_day=60)
        calculate_points = Scorer.calculate_points

        def add_a_workout_meanwhile(scorer, points):
            if not Workout.objects.filter(start_datetime__hour=18).exists():
                Workout.objects.create(
                    user=self.user,
                    sport_type='Run',
                    start_datetime=datetime.datetime(2026, 6, 2, 18, tzinfo=datetime.timezone.utc),
                    duration=datetime.timedelta(minutes=45),
                    intensity_category=2,
                )
            return calculate_points(scorer, points)

        with mock.patch.object(Scorer, 'calculate_points', autospec=True, side_effect=add_a_workout_meanwhile):
            self.add_workout(day=2, hour=8, minutes=45)
        # the run that follows also caps the workout that was added meanwhile
        recalc_points()
        self.assertEqual(self.points(goal), [45, 15])

    def test_workout_moved_to_an_earlier_day(self):
        goal = self.add_goal(max_per_day=60)
        self.add_workout(day=2, hour=18, minutes=45)
        workout = self.add_workout(day=20, hour=8, minutes=45)
        workout.start_datetime = datetime.datetime(2026, 6, 2, 8, tzinfo=datetime.timezone.utc)
        workout.save()
        recalc_points()
        self.assertEqual(self.points(goal), [45, 15])

    def test_goal_that_fails_does_not_stop_the_others(self):
        broken_goal = self.add_goal(max_per_day=60)
        goal = self.add_goal(max_per_day=60)
        # existing entries can still have a target of 0, update() skips the validation like they did
        ActivityGoal.objects.filter(pk=broken_goal.pk).update(goal=0)
        with self.assertLogs('custom_user.point_recalc', level='ERROR'):
            self.add_workout(day=2, hour=8, minutes=45)
            self.add_workout(day=2, hour=18, minutes=45)
        self.assertEqual(self.points(goal), [45, 15])
        # only the requests of the failed goal are left for the next run
        self.assertEqual(set(RecalcRequest.objects.values_list('goal', flat=True)), {broken_goal.pk})

        broken_goal = ActivityGoal.objects.get(pk=broken_goal.pk)
        broken_goal.goal = 100
        broken_goal.save()
        recalc_points()
        self.assertEqual(self.points(broken_goal), [45, 15])
        self.assertFalse(RecalcRequest.objects.exists())


class UserApiTest(TestCase):
    """ what users can see and change of the other participants of their competitions """

    def setUp(self):
        for task in ('custom_user.point_recalc.recalc_points', 'custom_user.models.welcome_email'):
            patcher = mock.patch(f'{task}.apply_async')
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

        self.user = CustomUser.objects.create(email='user@example.com', first_name='Test', last_name='User')
        self.other = CustomUser.objects.create(email='other@example.com', first_name='Other', last_name='User')
        self.stranger = CustomUser.objects.create(email='stranger@example.com', first_name='Stranger', last_name='User')
        competition = Competition.objects.create(
            owner=self.other,
            name='Test',
            start_date=datetime.date(2026, 6, 1),
            end_date=datetime.date(2026, 6, 30),
        )
        self.user.my_competitions.add(competition)

        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_other_users_cannot_be_opened_changed_or_deleted(self):
        for user, status_code in ((self.other, 403), (self.stranger, 404)):
            url = f'/api/user/{user.pk}/'
            username = user.username
            with self.subTest(user=user.email):
                self.assertEqual(self.client.get(url).status_code, status_code)
                self.assertEqual(self.client.patch(url, {'username': 'changed'}).status_code, status_code)
                self.assertEqual(self.client.put(url, {'username': 'changed'}).status_code, status_code)
                self.assertEqual(self.client.delete(url).status_code, status_code)
                user.refresh_from_db()
                self.assertEqual(user.username, username)

    def test_own_account_by_me_and_by_id(self):
        for lookup in ('me', self.user.pk):
            url = f'/api/user/{lookup}/'
            with self.subTest(lookup=lookup):
                self.assertEqual(self.client.get(url).json()['email'], 'user@example.com')
                response = self.client.patch(url, {'username': f'new-{lookup}'})
                self.assertEqual(response.status_code, 200)
                self.user.refresh_from_db()
                self.assertEqual(self.user.username, f'new-{lookup}')
        # the settings form deletes the account by its id
        self.assertEqual(self.client.delete(f'/api/user/{self.user.pk}/').status_code, 204)
        self.assertFalse(CustomUser.objects.filter(email='user@example.com').exists())

    def test_personal_goals_are_only_visible_to_the_user(self):
        users = {i['id']: i for i in self.client.get('/api/user/').json()}
        self.assertEqual(set(users), {self.user.pk, self.other.pk})
        for field in ('goal_active_days', 'goal_workout_minutes', 'goal_distance'):
            self.assertIn(field, users[self.user.pk])
            self.assertNotIn(field, users[self.other.pk])


class LongDurationTest(TestCase):
    """ durations of 24 hours and more """

    def setUp(self):
        for task in ('custom_user.point_recalc.recalc_points', 'custom_user.models.welcome_email'):
            patcher = mock.patch(f'{task}.apply_async')
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)
        self.user = CustomUser.objects.create(email='user@example.com', first_name='Test', last_name='User')

    def add_ride(self, hours, days_ago=1):
        return Workout.objects.create(
            user=self.user,
            sport_type='Ride',
            start_datetime=timezone.now() - datetime.timedelta(days=days_ago),
            duration=datetime.timedelta(hours=hours),
            intensity_category=2,
        )

    def test_estimates_use_the_full_duration(self):
        short, long = self.add_ride(hours=3), self.add_ride(hours=30)
        self.assertEqual(long.duration_seconds, 30 * 60 * 60)
        self.assertEqual(long.duration_minutes, 30 * 60)
        self.assertAlmostEqual(float(long.kcal), 10 * float(short.kcal), places=1)
        self.assertAlmostEqual(float(long.distance), 10 * float(short.distance), places=1)

    def test_weekly_email_with_more_than_a_day_of_workouts(self):
        for days_ago in range(1, 6):
            self.add_ride(hours=5, days_ago=days_ago)
        emails = 'custom_user.emails.celery_emails'
        with (
            mock.patch(f'{emails}.openai_quote', return_value=None),
            mock.patch(f'{emails}.send_email'),
            mock.patch(f'{emails}.render_to_string', return_value='') as render,
        ):
            weekly_email(self.user.pk)
        minutes = render.call_args.args[1]['goals']['minutes']
        self.assertEqual(minutes, {'recorded': 25 * 60, 'target': 150, 'percent': 100})
